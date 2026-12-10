"""Indice de Infeccao Historica (E3). Por dia d:

    IIH(d) = soma, nos `janela_iih_dias` dias ate' d, de severidade(dia) x pressao(dia) x (1 - protecao) x decaimento^k
             (k = dias antes de d), em 0-100: 100 = IIH_REFERENCIA eventos "completos" (severidade 1) com pressao 1 no
             proprio dia.

severidade(dia) = soma das severidades dos eventos OBSERVADOS que terminaram no dia. pressao(dia) = a da pressao de
inoculo (E2); dia sem leitura usa a ultima dos `DIAS_PRESSAO_VALIDA` dias anteriores, senao 0. Protecao = a do
fungicida aplicado (E5, `protecao.por_dia`). Parametros provisorios (pendencia P4 do plano); `pesos` do modelo pode trazer "iih_referencia"."""
import json
from datetime import date, timedelta

DECAIMENTO_PADRAO = 0.9
JANELA_PADRAO = 14
IIH_REFERENCIA = 2.0
FAIXAS_PADRAO = (25, 50, 75)
NOMES_FAIXAS = ("Baixo", "Médio", "Alto", "Muito alto")
DIAS_PRESSAO_VALIDA = 7


def _json(texto, padrao):
    try:
        valor = json.loads(texto) if texto else None
    except (TypeError, ValueError):
        valor = None
    return valor if valor is not None else padrao


def faixa(valor, cortes):
    if valor is None:
        return None
    for corte, nome in zip(cortes, NOMES_FAIXAS):
        if valor < corte:
            return nome
    return NOMES_FAIXAS[len(cortes)] if len(cortes) < len(NOMES_FAIXAS) else NOMES_FAIXAS[-1]


def configuracao(modelo):
    pesos = _json(modelo.get("pesos"), {})
    cortes = _json(modelo.get("faixas_iih"), list(FAIXAS_PADRAO))
    return {
        "janela": int(modelo.get("janela_iih_dias") or JANELA_PADRAO),
        "decaimento": DECAIMENTO_PADRAO if modelo.get("decaimento_iih") is None else modelo["decaimento_iih"],
        "referencia": (pesos.get("iih_referencia") if isinstance(pesos, dict) else None) or IIH_REFERENCIA,
        "cortes": [float(c) for c in cortes][:3],
    }


def _dias(inicio, fim):
    d, fim = date.fromisoformat(inicio), date.fromisoformat(fim)
    while d <= fim:
        yield d.isoformat()
        d += timedelta(days=1)


def pressao_assumida(modelo):
    """Pressao usada quando a fazenda nao tem NENHUM dado de esporos da doenca (doenca nao monitorada pelo BioScout,
    ou lida so' longe dali): a do modelo (padrao 1 = assume inoculo presente; o IIH fica so' climatico)."""
    valor = modelo.get("pressao_sem_monitoramento")
    return 1.0 if valor is None else float(valor)


def calcular(site, modelo, eventos, inoculo_por_dia, favoraveis, qualidade, inicio, fim, protecao=None):
    """Linhas de `fito_indice_diario` de `inicio` a `fim` (dias observados). `favoraveis` = {dia: [favoraveis,
    horas]}, `qualidade` = {dia: {...}} (vai pro JSON), `inoculo_por_dia` = {dia: linha de fito_inoculo_diario};
    vazio = sem esporos dessa doenca na fazenda -> `pressao_assumida` todo dia."""
    cfg = configuracao(modelo)
    assumida = None if inoculo_por_dia else pressao_assumida(modelo)
    sev = {}
    for e in eventos:
        if e["origem"] == "observado":
            sev[e["fim"][:10]] = sev.get(e["fim"][:10], 0) + e["severidade"]

    linhas, ultima_pressao, contribuicoes = [], None, []
    for dia in _dias(inicio, fim):
        ino = inoculo_por_dia.get(dia) or {}
        if ino.get("pressao") is not None:
            ultima_pressao = (dia, ino["pressao"])
        pressao = assumida
        if ultima_pressao and (date.fromisoformat(dia) - date.fromisoformat(ultima_pressao[0])).days <= DIAS_PRESSAO_VALIDA:
            pressao = ultima_pressao[1]
        prot = (protecao or {}).get(dia) or {}
        valor_prot = prot.get("protecao", 0.0)
        contribuicoes = (contribuicoes + [sev.get(dia, 0) * (pressao or 0) * (1 - valor_prot)])[-cfg["janela"]:]
        soma = sum(c * cfg["decaimento"] ** k for k, c in enumerate(reversed(contribuicoes)))
        iih = round(min(100.0, 100 * soma / cfg["referencia"]), 1)
        fav = favoraveis.get(dia) or [0, 0]
        linhas.append({
            "site_name": site, "doenca_en": modelo["doenca_en"], "data": dia, "modelo_id": modelo["id"],
            "iih": iih, "iih_faixa": faixa(iih, cfg["cortes"]), "irf": None, "irf_faixa": None,
            "pressao_inoculo": pressao, "protecao": valor_prot, "horas_favoraveis": fav[0],
            "severidade_dia": round(sev.get(dia, 0), 3),
            "qualidade": json.dumps({**(qualidade.get(dia) or {}), "horas": fav[1],
                                     "dias_sem_leitura": ino.get("dias_sem_leitura"),
                                     **({"pressao_assumida": True} if assumida is not None else {}),
                                     **({"aplicacao": prot["aplicacao"], "lavada": prot["lavada"]} if prot else {})},
                                    ensure_ascii=False),
        })
    return linhas
