"""Processamento do motor (E1: so' o clima diario). Um por vez; grava o log em `fito_processamento`."""
import threading
from datetime import date, timedelta

import models
import weather_forecast

from . import clima_diario

DIAS_REPROCESSAR = 15  # rodada diaria refaz os ultimos 15 dias (+ previsao); ponto novo = todo o historico guardado

_trava = threading.Lock()
_estado = {"rodando": False, "pct": None}


def estado():
    return dict(_estado)


def rodar(resolver, tipo="diario", completo=False, disparado_por=None, extra=None):
    """`resolver()` -> (ligacoes {site: (principal, reserva)}, pontos {chave: {chave, tipo, lat, lon, descricao,
    store_tipo, store_chave, origem}}). Devolve o id do processamento ou None se ja' havia um rodando."""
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
            _estado["pct"] = int(100 * i / len(pontos))
        resumo = {"fazendas": len(ligacoes), "pontos": len(pontos), "dias_gravados": dias, "sem_dados": sem_dados,
                  "completo": completo, **(extra or {})}
        models.fito_finalizar_processamento(proc, resumo, erros)
        return proc
    except Exception as exc:
        if proc:
            models.fito_finalizar_processamento(proc, {}, [str(exc)[:300]])
        raise
    finally:
        _estado.update(rodando=False, pct=None)
        _trava.release()
