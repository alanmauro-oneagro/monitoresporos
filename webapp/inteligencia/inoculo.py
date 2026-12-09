"""Pressao de inoculo diaria (E2): uma linha por fazenda, doenca e dia, a partir das leituras do BioScout.

Fazenda real: a leitura do dia (a mesma que o site ja' usa -- `data_reader.build_disease_concentration_lookup`:
uma por dia, a mais recente, ou a maior quando uma veio de doenca fundida). Fazenda estimada: o mesmo IDW dia a
dia da aba Graficos (`virtual_farms.interpolar_serie_diaria`) com as fazendas reais dentro do raio. O status e'
o `data_reader.compute_status` com os limiares da propria leitura."""
from datetime import date, timedelta

import data_reader
import virtual_farms

INICIO_HISTORICO = "2025-10-01"
VARIACAO_TENDENCIA = 0.2  # media de 3 dias 20% acima/abaixo da de 7 dias = subindo/caindo
MINIMO_TENDENCIA = 1.0  # e pelo menos 1 esporo/m3 de diferenca (evita "subindo" de 0,1 pra 0,2)


def _dias(inicio, fim):
    d, fim = date.fromisoformat(inicio), date.fromisoformat(fim)
    while d <= fim:
        yield d.isoformat()
        d += timedelta(days=1)


def _media(valores):
    valores = [v for v in valores if v is not None]
    return round(sum(valores) / len(valores), 2) if valores else None


def tendencia(media_3d, media_7d):
    if media_3d is None or media_7d is None:
        return None
    diferenca = media_3d - media_7d
    if abs(diferenca) >= MINIMO_TENDENCIA and abs(diferenca) > VARIACAO_TENDENCIA * media_7d:
        return "subindo" if diferenca > 0 else "caindo"
    return "estavel"


def _montar(site, doenca_en, valores, fim, origem_valor):
    """`valores` = {dia: (concentracao, warn, danger)} so' dos dias com valor. Linhas de cada dia desde o 1o
    valor (nunca antes de INICIO_HISTORICO) ate' `fim`; dia sem valor = 'sem_leitura'."""
    datas = sorted(d for d in valores if d >= INICIO_HISTORICO)
    if not datas or datas[0] > fim:
        return []
    linhas, janela, ultimo, limiares = [], [], None, (None, None)
    for dia in _dias(datas[0], fim):
        conc, warn, danger = valores.get(dia, (None, None, None))
        if conc is not None:
            ultimo, limiares = dia, (warn, danger)
        janela = (janela + [conc])[-7:]
        m3, m7 = _media(janela[-3:]), _media(janela)
        linhas.append({
            "site_name": site, "doenca_en": doenca_en, "data": dia,
            "concentracao": conc, "media_3d": m3, "media_7d": m7,
            "pressao": (round(min(1.0, conc / limiares[1]), 3) if conc is not None and limiares[1] else None),
            "tendencia": tendencia(m3, m7),
            "status_bioscout": data_reader.compute_status(conc, warn, danger) if conc is not None else None,
            "origem": origem_valor if conc is not None else "sem_leitura",
            "dias_sem_leitura": (date.fromisoformat(dia) - date.fromisoformat(ultimo)).days,
            "limiar_atencao": limiares[0], "limiar_perigo": limiares[1],
        })
    return linhas


def serie_real(site, doenca_en, leituras, fim):
    """`leituras` = lista do lookup (`build_disease_concentration_lookup`) dessa fazenda e doenca."""
    valores = {l["data"]: (l["concentracao"], l.get("warn"), l.get("danger")) for l in leituras}
    return _montar(site, doenca_en, valores, fim, "leitura")


def serie_idw(site, doenca_en, vizinhas, lookup, fim):
    """Fazenda estimada: IDW dia a dia das fazendas reais `vizinhas` [(site, km)]. Limiares do dia = os da
    leitura da vizinha mais perto que leu naquele dia."""
    por_vizinha = {real: {h["data"]: h for h in lookup.get((real, doenca_en), [])} for real, _ in vizinhas}
    datas = sorted({d for m in por_vizinha.values() for d in m if d >= INICIO_HISTORICO})
    if not datas:
        return []
    dias = list(_dias(datas[0], fim))
    serie = virtual_farms.interpolar_serie_diaria(
        vizinhas, dias, lambda real, dia: (por_vizinha.get(real, {}).get(dia) or {}).get("concentracao"))
    valores = {}
    for dia, v in zip(dias, serie):
        if v is None:
            continue
        perto = next(por_vizinha[real][dia] for real, _ in vizinhas if dia in por_vizinha.get(real, {}))
        valores[dia] = (round(v, 2), perto.get("warn"), perto.get("danger"))
    return _montar(site, doenca_en, valores, fim, "idw")


def calcular(site, doenca_en, vizinhas, lookup, fim):
    """`vizinhas` None = fazenda real (leituras dela); lista = fazenda estimada (IDW)."""
    if vizinhas is None:
        return serie_real(site, doenca_en, lookup.get((site, doenca_en), []), fim)
    return serie_idw(site, doenca_en, vizinhas, lookup, fim)
