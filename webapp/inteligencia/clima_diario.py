"""Clima diario consolidado por ponto de clima, a partir das horas JA' GUARDADAS pelo `weather_forecast`
(Open-Meteo ou estacao oficial) -- nenhuma chamada de rede nova (cota da Open-Meteo)."""

UR_MOLHADA = 90  # horas com UR >= 90% (indicador de molhamento inferido)


def agregar_dia(valores):
    """`valores` = lista de [temp, ur, chuva, vento] das horas do dia. Hora valida = com temperatura.
    Devolve os agregados ou None se o dia nao tem hora valida."""
    validas = [v for v in valores if v and v[0] is not None]
    if not validas:
        return None
    temps = [v[0] for v in validas]
    urs = [v[1] for v in validas if len(v) > 1 and v[1] is not None]
    chuvas = [v[2] for v in validas if len(v) > 2 and v[2] is not None]
    return {
        "temp_media": round(sum(temps) / len(temps), 2),
        "temp_min": round(min(temps), 2),
        "temp_max": round(max(temps), 2),
        "ur_media": round(sum(urs) / len(urs), 2) if urs else None,
        "horas_ur90": sum(1 for u in urs if u >= UR_MOLHADA) if urs else None,
        "chuva_mm": round(sum(chuvas), 2) if chuvas else None,
        "horas_validas": len(validas),
    }


def agregar_por_dia(horas, hoje, ponto_chave, origem_passado, fonte=None, inicio=None, so_ate_hoje=False):
    """Linhas de `fito_clima_diario` a partir das horas {"AAAA-MM-DDTHH:MM": [temp, ur, chuva, vento]}.
    Dia antes de `hoje` = `origem_passado` ("modelo" na Open-Meteo, "medido" na estacao); hoje e depois =
    "previsto" (hoje ainda tem horas de previsao). `so_ate_hoje` (estacao) ignora o futuro e marca hoje como
    `origem_passado` (so' tem o que ja' foi medido). `inicio` = so' a partir desse dia (reprocessamento curto)."""
    por_dia = {}
    for t, v in horas.items():
        dia = t[:10]
        if (inicio and dia < inicio) or (so_ate_hoje and dia > hoje):
            continue
        por_dia.setdefault(dia, []).append(v)
    linhas = []
    for dia in sorted(por_dia):
        agregado = agregar_dia(por_dia[dia])
        if not agregado:
            continue
        if so_ate_hoje or dia < hoje:
            origem = origem_passado
        else:
            origem = "previsto"
        linhas.append({"ponto_chave": ponto_chave, "data": dia, "origem": origem, "fonte": fonte, **agregado})
    return linhas
