"""Processamento do motor: clima diario (E1) e pressao de inoculo (E2). Um por vez; grava o log em
`fito_processamento`."""
import threading
from datetime import date, timedelta

import models
import weather_forecast

from . import clima_diario, inoculo

DIAS_REPROCESSAR = 15  # rodada diaria refaz os ultimos 15 dias (+ previsao); ponto novo = todo o historico guardado

_trava = threading.Lock()
_estado = {"rodando": False, "pct": None}


def estado():
    return dict(_estado)


def rodar(resolver, tipo="diario", completo=False, disparado_por=None, extra=None, fontes_inoculo=None):
    """`resolver()` -> (ligacoes {site: (principal, reserva)}, pontos {chave: {chave, tipo, lat, lon, descricao,
    store_tipo, store_chave, origem}}). `fontes_inoculo()` -> {doencas, fazendas {site: None (real) ou vizinhas
    [(site, km)] (estimada)}, lookup, hoje}. Devolve o id do processamento ou None se ja' havia um rodando."""
    if not _trava.acquire(blocking=False):
        return None
    proc = None
    try:
        _estado.update(rodando=True, pct=0)
        proc = models.fito_iniciar_processamento(tipo, disparado_por)
        ligacoes, pontos = resolver()
        models.fito_gravar_pontos(list(pontos.values()), ligacoes)
        ja_tem = models.fito_resumo_clima()
        erros, sem_dados, dias = [], [], 0
        for i, (chave, ponto) in enumerate(pontos.items(), 1):
            try:
                horas, hoje, fonte = weather_forecast.horas_guardadas(ponto["store_tipo"], ponto["store_chave"])
                if not horas:
                    sem_dados.append(chave)
                    continue
                inicio = None
                if not completo and chave in ja_tem:
                    inicio = (date.fromisoformat(hoje) - timedelta(days=DIAS_REPROCESSAR)).isoformat()
                estacao = ponto["origem"] == "medido"
                linhas = clima_diario.agregar_por_dia(horas, hoje, chave, ponto["origem"], fonte=fonte,
                                                      inicio=inicio, so_ate_hoje=estacao)
                dias += models.fito_gravar_clima_diario(linhas)
            except Exception as exc:  # um ponto com problema nao derruba os outros
                erros.append(f"{chave}: {str(exc)[:200]}")
            _estado["pct"] = int(50 * i / len(pontos))
        resumo = {"fazendas": len(ligacoes), "pontos": len(pontos), "dias_gravados": dias, "sem_dados": sem_dados,
                  "completo": completo, **(extra or {})}
        if fontes_inoculo:
            resumo.update(_rodar_inoculo(fontes_inoculo(), completo, erros))
        models.fito_finalizar_processamento(proc, resumo, erros)
        return proc
    except Exception as exc:
        if proc:
            models.fito_finalizar_processamento(proc, {}, [str(exc)[:300]])
        raise
    finally:
        _estado.update(rodando=False, pct=None)
        _trava.release()


def _rodar_inoculo(fontes, completo, erros):
    """Serie inteira em memoria (as medias precisam dos dias de antes); grava tudo na 1a vez de cada fazenda e
    doenca (ou `completo`), senao so' os ultimos DIAS_REPROCESSAR dias."""
    ja_tem = models.fito_resumo_inoculo()
    hoje = fontes["hoje"]
    corte = (date.fromisoformat(hoje) - timedelta(days=DIAS_REPROCESSAR)).isoformat()
    pares = [(site, doenca, viz) for site, viz in fontes["fazendas"].items() for doenca in fontes["doencas"]]
    series = gravados = 0
    for i, (site, doenca, vizinhas) in enumerate(pares, 1):
        try:
            linhas = inoculo.calcular(site, doenca, vizinhas, fontes["lookup"], hoje)
            if linhas:
                series += 1
                if not completo and (site, doenca) in ja_tem:
                    linhas = [l for l in linhas if l["data"] >= corte]
                gravados += models.fito_gravar_inoculo(linhas)
        except Exception as exc:
            erros.append(f"inóculo {site} / {doenca}: {str(exc)[:200]}")
        _estado["pct"] = 50 + int(50 * i / len(pares))
    return {"inoculo_series": series, "inoculo_dias": gravados}
