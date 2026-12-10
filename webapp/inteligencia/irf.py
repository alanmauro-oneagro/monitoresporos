"""Indice de Risco Futuro (E4): risco de novas infeccoes nos proximos 5 dias (d+1..d+5).

Por dia alvo:  irf_dia = 100 x favorabilidade x pressao de inoculo atual x (1 - protecao) x confianca
    favorabilidade = soma das severidades dos eventos PREVISTOS que terminam no dia (mesma deteccao da E3), teto 1;
    pressao = a do IIH de hoje (ultima leitura dos 7 dias); protecao = a do fungicida no dia alvo (E5);
    confianca = CONFIANCA_DISTANCIA[dias a frente] x desconto das horas que so' sao favoraveis por causa da chuva
                (cada uma vale a probabilidade de chover no dia).
IRF = o maior irf_dia dos 5 dias (0-100), faixas como o IIH. Parametros provisorios (P4)."""
from datetime import date, timedelta

from . import eventos as ev
from .indices import FAIXAS_PADRAO, _json, faixa

DIAS = 5
CONFIANCA_DISTANCIA = (1.0, 0.9, 0.8, 0.7, 0.6)


def cortes(modelo):
    return [float(c) for c in _json(modelo.get("faixas_irf"), list(FAIXAS_PADRAO))][:3]


def prever(modelo, horas, eventos_lista, hoje, pressao, prob_chuva, protecao=None):
    """(dias [{data_alvo, dias_a_frente, horas_clima, horas_favoraveis, horas_so_chuva, severidade, chuva_mm,
    chuva_prob, confianca, favorabilidade, irf, irf_faixa}], irf, irf_faixa)."""
    cfg_cortes = cortes(modelo)
    sev = {}
    for e in eventos_lista:
        if e["origem"] == "previsto":
            sev[e["fim"][:10]] = sev.get(e["fim"][:10], 0) + e["severidade"]
    base = date.fromisoformat(hoje)
    alvos = {(base + timedelta(days=k)).isoformat(): k for k in range(1, DIAS + 1)}
    por_dia = {d: {"horas_clima": 0, "horas_favoraveis": 0, "horas_so_chuva": 0, "chuva_mm": 0.0} for d in alvos}
    limite_chuva = modelo.get("chuva_molha_mm")
    limite_chuva = 0.2 if limite_chuva is None else limite_chuva
    for t, v in horas.items():
        d = por_dia.get(t[:10])
        if d is None or not v or v[0] is None:
            continue
        chuva = (v[2] if len(v) > 2 else 0) or 0
        d["horas_clima"] += 1
        d["chuva_mm"] += chuva
        if ev.hora_favoravel(modelo, v[0], v[1], chuva):
            d["horas_favoraveis"] += 1
            if not modelo.get("agua_livre_inibe") and (v[1] is None or v[1] < modelo["ur_min"]) and chuva > limite_chuva:
                d["horas_so_chuva"] += 1
    dias = []
    for dia, k in sorted(alvos.items()):
        d = por_dia[dia]
        prob = prob_chuva.get(dia)
        confianca = CONFIANCA_DISTANCIA[k - 1]
        if prob is not None and d["horas_favoraveis"]:
            confianca *= 1 - d["horas_so_chuva"] / d["horas_favoraveis"] * (1 - prob / 100)
        favorabilidade = min(1.0, sev.get(dia, 0))
        prot = ((protecao or {}).get(dia) or {}).get("protecao", 0.0)
        irf_dia = round(100 * favorabilidade * (pressao or 0) * (1 - prot) * confianca, 1)
        dias.append({**d, "data_alvo": dia, "dias_a_frente": k, "chuva_mm": round(d["chuva_mm"], 2),
                     "protecao": prot, "protegido": 1 if prot > 0 else 0,
                     "chuva_prob": prob, "severidade": round(sev.get(dia, 0), 3), "confianca": round(confianca, 3),
                     "favorabilidade": round(100 * favorabilidade, 1), "irf": irf_dia,
                     "irf_faixa": faixa(irf_dia, cfg_cortes)})
    irf = max((d["irf"] for d in dias), default=0.0)
    return dias, irf, faixa(irf, cfg_cortes)
