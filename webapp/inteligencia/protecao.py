"""Protecao da lavoura pelo fungicida (E5). Regra provisoria do Alan (10/12/2026, P4): cada aplicacao protege 100% no
dia e cai em linha reta ate' 0 no fim do residual (quimico `residual_padrao_dias`, biologico `residual_biologico_dias`;
aplicacao com os dois = o maior); chuva acumulada de `chuva_lavagem_mm` ou mais nas `lavagem_horas` depois da aplicacao
(contadas do meio-dia) corta `lavagem_corte` da protecao que sobra, a partir do dia em que a chuva chegou la'.
Protecao do dia = a maior entre as aplicacoes (por fazenda: qualquer talhao)."""
from datetime import date, datetime, timedelta

import models


def parametros(modelo):
    p = {}
    for campo, padrao in models.FITO_PROTECAO_PADRAO.items():
        valor = modelo.get(campo)
        p[campo] = padrao if valor is None else float(valor)
    return p


def por_dia(aplicacoes, modelo, horas):
    """{dia: {"protecao": 0-1, "aplicacao": data da aplicacao que vale, "lavada": bool}} dos dias com protecao."""
    p = parametros(modelo)
    chuva = {t: ((v[2] if v and len(v) > 2 else 0) or 0) for t, v in horas.items()}
    resultado = {}
    for a in aplicacoes:
        residual = max(p["residual_padrao_dias"] if "quimico" in a["tipos"] else 0,
                       p["residual_biologico_dias"] if "biologico" in a["tipos"] else 0)
        if residual <= 0:
            continue
        inicio = datetime.fromisoformat(a["data"] + "T12:00")
        soma, dia_lavagem = 0.0, None
        for h in range(int(p["lavagem_horas"])):
            t = (inicio + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00")
            soma += chuva.get(t, 0)
            if soma >= p["chuva_lavagem_mm"] > 0:
                dia_lavagem = t[:10]
                break
        d0 = date.fromisoformat(a["data"])
        for k in range(int(residual)):
            dia = (d0 + timedelta(days=k)).isoformat()
            valor = 1 - k / residual
            lavada = dia_lavagem is not None and dia >= dia_lavagem
            if lavada:
                valor *= 1 - p["lavagem_corte"]
            if valor > (resultado.get(dia) or {}).get("protecao", 0):
                resultado[dia] = {"protecao": round(valor, 3), "aplicacao": a["data"], "lavada": lavada}
    return resultado
