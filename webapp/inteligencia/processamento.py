"""Processamento do motor: clima diario (E1), pressao de inoculo (E2), eventos e IIH (E3), IRF e
previsao de 5 dias (E4), protecao (E5) e alertas (E6). Um por vez; grava o log em
`fito_processamento`."""
import threading
from datetime import date, timedelta

import models
import weather_forecast

from . import alertas as alertas_mod, aplicacoes as aplicacoes_manejos, clima_diario, eventos, indices, inoculo, irf, protecao as protecao_mod

DIAS_ALERTAS = 30  # 1a vez / "Refazer todo o historico": simula os alertas dos ultimos 30 dias
DIAS_REPROCESSAR = 15  # rodada diaria refaz os ultimos 15 dias (+ previsao); ponto novo = todo o historico guardado

_trava = threading.Lock()
_estado = {"rodando": False, "pct": None}


def estado():
    return dict(_estado)


def _horas(chave, store_tipo, store_chave):
    """Horas do arquivo de clima + as de antes dele buscadas na base de arquivo (`fito_clima_horario`, so' pontos
    Open-Meteo). O arquivo de clima vale por cima."""
    horas, hoje, fonte = weather_forecast.horas_guardadas(store_tipo, store_chave)
    if store_tipo == "pontos":
        antigas = models.fito_clima_horario(chave)
        if antigas:
            horas = {**antigas, **horas}
    return horas, hoje, fonte


def rodar(resolver, tipo="diario", completo=False, disparado_por=None, extra=None, fontes_inoculo=None,
          doencas=None, historico=None):
    """`resolver()` -> (ligacoes {site: (principal, reserva)}, pontos {chave: {chave, tipo, lat, lon, descricao,
    store_tipo, store_chave, origem}}). `fontes_inoculo()` -> {doencas, fazendas {site: None (real) ou vizinhas
    [(site, km)] (estimada)}, lookup, hoje}. `doencas` = as que o motor acompanha (as do Brasil em Doenças e
    Culturas; None = todos os modelos ativos). Devolve o id do processamento ou None se ja' havia um rodando."""
    if not _trava.acquire(blocking=False):
        return None
    proc = None
    try:
        _estado.update(rodando=True, pct=0)
        proc = models.fito_iniciar_processamento(tipo, disparado_por)
        ligacoes, pontos = resolver()
        models.fito_gravar_pontos(list(pontos.values()), ligacoes)
        erros, sem_dados, dias = [], [], 0
        extra = dict(extra or {})
        if historico:
            # Clima de antes do arquivo de clima (base de arquivo): o que chegou de novo muda o historico inteiro.
            achado, erros_hist = historico(pontos, lambda f: _estado.update(pct=int(20 * f)))
            extra.update(achado)
            erros += erros_hist
            if achado.get("clima_historico_dias"):
                completo = True
        ja_tem = models.fito_resumo_clima()
        for i, (chave, ponto) in enumerate(pontos.items(), 1):
            try:
                horas, hoje, fonte = _horas(chave, ponto["store_tipo"], ponto["store_chave"])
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
            _estado["pct"] = (20 if historico else 0) + int((30 if historico else 50) * i / len(pontos))
        resumo = {"fazendas": len(ligacoes), "pontos": len(pontos), "dias_gravados": dias, "sem_dados": sem_dados,
                  "completo": completo, **extra}
        if fontes_inoculo:
            resumo.update(_rodar_inoculo(fontes_inoculo(), completo, erros))
        resumo.update(_rodar_eventos(ligacoes, pontos, completo, erros, doencas))
        try:
            resumo.update(rodar_alertas(ligacoes, completo))
        except Exception as exc:
            erros.append(f"alertas: {str(exc)[:200]}")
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
        _estado["pct"] = 50 + int(25 * i / len(pares))
    return {"inoculo_series": series, "inoculo_dias": gravados}


def _store(chave):
    """'estacao:BR:A917' -> ('estacoes', 'BR:A917'); 'om:-13.1,-55.2' -> ('pontos', '-13.1,-55.2')."""
    prefixo, resto = chave.split(":", 1)
    return ("estacoes" if prefixo == "estacao" else "pontos"), resto


def _horas_da_fazenda(principal, reserva, pontos, cache):
    """Horas do ponto principal; as que faltam (ex.: previsao, quando o principal e' estacao) vem da reserva.
    Devolve (horas, agora, qualidade {dia: {principal, reserva}})."""
    def ler(chave):
        if chave not in cache:
            tipo, store_chave = _store(chave)
            horas, _hoje, _fonte = _horas(chave, tipo, store_chave)
            cache[chave] = (horas, weather_forecast.hora_atual_guardada(tipo, store_chave))
        return cache[chave]
    horas_p, agora = ler(principal)
    horas_r = ler(reserva)[0] if reserva and reserva in pontos else {}
    juntas, qualidade = {}, {}
    for t, v in horas_r.items():
        juntas[t] = v
        qualidade.setdefault(t[:10], {"principal": 0, "reserva": 0})["reserva"] += 1
    for t, v in horas_p.items():
        q = qualidade.setdefault(t[:10], {"principal": 0, "reserva": 0})
        if t in juntas:
            q["reserva"] -= 1
        q["principal"] += 1
        juntas[t] = v
    return juntas, agora, qualidade


def _prob_da_fazenda(principal, reserva, cache):
    """Probabilidade de chuva por dia: a do ponto principal; dias que faltam vem da reserva."""
    resultado = {}
    for chave in (reserva, principal):
        if chave:
            if chave not in cache:
                cache[chave] = weather_forecast.prob_chuva_guardada(*_store(chave))
            resultado.update(cache[chave])
    return resultado


def _rodar_eventos(ligacoes, pontos, completo, erros, doencas=None):
    """Eventos (observados + previstos) e IIH de cada fazenda com clima x modelo ativo. Serie inteira em memoria;
    grava tudo na 1a vez (ou `completo`), senao so' o que termina nos ultimos DIAS_REPROCESSAR dias. Modelo com
    parametro faltando fica de fora (lista `modelos_incompletos` no resumo, nao e' erro)."""
    modelos, incompletos = [], []
    for m in models.fito_modelos(so_ativos=True):
        if doencas is not None and m["doenca_en"] not in doencas:
            continue
        if eventos.parametros_faltando(m):
            incompletos.append(m["doenca_en"])
        else:
            modelos.append(m)
    ja_tem = models.fito_resumo_indices()
    aplicacoes = aplicacoes_manejos.todas()
    n_aplicacoes = sum(len(c) for c, _f in aplicacoes.values())
    n_sem_data = sum(len(f) for _c, f in aplicacoes.values())
    cache, prob_cache, n_eventos, n_dias, n_previsao = {}, {}, 0, 0, 0
    itens = list(ligacoes.items())
    for i, (site, (principal, reserva)) in enumerate(itens, 1):
        try:
            if principal not in pontos:
                continue
            horas, agora, qualidade = _horas_da_fazenda(principal, reserva, pontos, cache)
            if not horas:
                continue
            hoje = agora[:10]
            primeiro = max(inoculo.INICIO_HISTORICO, min(horas)[:10])
            if primeiro > hoje:
                continue
            corte = (date.fromisoformat(hoje) - timedelta(days=DIAS_REPROCESSAR)).isoformat()
            for m in modelos:
                doenca = m["doenca_en"]
                novo = completo or (site, doenca) not in ja_tem
                lista = eventos.detectar(m, horas, agora)
                prot = protecao_mod.por_dia((aplicacoes.get(site) or ([], []))[0], m, horas)
                n_eventos += models.fito_gravar_eventos(site, doenca, m["id"], lista, desde=None if novo else corte)
                linhas = indices.calcular(
                    site, m, lista, {l["data"]: l for l in models.fito_inoculo(site, doenca)},
                    eventos.horas_favoraveis_por_dia(m, horas), qualidade, primeiro, hoje, protecao=prot)
                if linhas and linhas[-1]["data"] == hoje:
                    previsao, valor, faixa = irf.prever(m, horas, lista, hoje, linhas[-1]["pressao_inoculo"],
                                                        _prob_da_fazenda(principal, reserva, prob_cache), protecao=prot)
                    linhas[-1].update(irf=valor, irf_faixa=faixa)
                    n_previsao += models.fito_gravar_previsao([
                        {**d, "site_name": site, "doenca_en": doenca, "data_rodada": hoje, "modelo_id": m["id"],
                         "pressao": linhas[-1]["pressao_inoculo"]} for d in previsao])
                if not novo:
                    linhas = [l for l in linhas if l["data"] >= corte]
                n_dias += models.fito_gravar_indices(linhas)
        except Exception as exc:
            erros.append(f"eventos {site}: {str(exc)[:200]}")
        _estado["pct"] = 75 + int(25 * i / max(1, len(itens)))
    return {"eventos": n_eventos, "indice_dias": n_dias, "previsao_dias": n_previsao, "modelos": len(modelos),
            "modelos_incompletos": incompletos, "aplicacoes": n_aplicacoes, "aplicacoes_sem_data": n_sem_data}


def rodar_alertas(ligacoes, completo=False):
    """Avalia as regras dia a dia, do ultimo dia avaliado (refeito) ate' o ultimo dia com indices; 1a vez ou
    `completo` = apaga a lista e simula os ultimos DIAS_ALERTAS dias (modo sombra)."""
    hoje = models.fito_ultimo_dia_indices()
    if not hoje:
        return {"alertas_novos": 0, "alertas_resolvidos": 0}
    inicio_janela = (date.fromisoformat(hoje) - timedelta(days=DIAS_ALERTAS - 1)).isoformat()
    ate = models.get_setting("fito_alertas_ate")
    if completo or not ate:
        models.fito_apagar_alertas()
        inicio = inicio_janela
    else:
        inicio = max(min(ate, hoje), inicio_janela)
    regras = models.fito_regras_alerta()
    principais = {s: v[0] for s, v in ligacoes.items()}
    dados = models.fito_dados_alertas(inicio, hoje)
    novos = resolvidos = 0
    dia = date.fromisoformat(inicio)
    while dia.isoformat() <= hoje:
        n, r = models.fito_aplicar_alertas(dia.isoformat(), alertas_mod.avaliar(dia.isoformat(), regras, dados,
                                                                                principais))
        novos, resolvidos = novos + n, resolvidos + r
        dia += timedelta(days=1)
    models.set_setting("fito_alertas_ate", hoje)
    return {"alertas_novos": novos, "alertas_resolvidos": resolvidos}
