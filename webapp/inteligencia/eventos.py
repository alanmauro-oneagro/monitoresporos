"""Eventos favoraveis a' infeccao (E3): sequencia CONTINUA de horas favoraveis (temperatura na faixa do modelo e
molhamento inferido -- UR >= ur_min ou chuva > chuva_molha_mm; o inverso da chuva quando a agua livre inibe) com
pelo menos `molhamento_min_h` horas favoraveis. Interrupcoes de ate' `tolerancia_interrupcao_h` horas nao quebram o
evento (as horas da interrupcao nao contam na duracao). Hora que falta no clima conta como interrupcao."""
from datetime import datetime, timedelta

FATOR_TEMP_NA_BORDA = 0.5  # severidade na temperatura minima/maxima; 1 dentro da faixa otima (provisorio, P4)
SEVERIDADE_MAXIMA = 3.0
CAMPOS_OBRIGATORIOS = ("temp_min", "temp_max", "ur_min", "molhamento_min_h")


def parametros_faltando(modelo):
    return [c for c in CAMPOS_OBRIGATORIOS if modelo.get(c) is None]


def hora_favoravel(modelo, temp, ur, chuva):
    """Mesma regra de `app.calc_risco_diario_pct`, com os parametros do modelo."""
    if temp is None or not (modelo["temp_min"] <= temp <= modelo["temp_max"]):
        return False
    if ur is None:
        return False
    chuva = chuva or 0
    limite_chuva = modelo.get("chuva_molha_mm")
    limite_chuva = 0.2 if limite_chuva is None else limite_chuva
    if modelo.get("agua_livre_inibe"):
        return ur >= modelo["ur_min"] and chuva <= limite_chuva
    return ur >= modelo["ur_min"] or chuva > limite_chuva


def fator_temperatura(modelo, temp):
    ot_min, ot_max = modelo.get("temp_otima_min"), modelo.get("temp_otima_max")
    if ot_min is None or ot_max is None or ot_min <= temp <= ot_max:
        return 1.0
    if temp < ot_min:
        borda, otimo = modelo["temp_min"], ot_min
    else:
        borda, otimo = modelo["temp_max"], ot_max
    if otimo == borda:
        return 1.0
    return round(1 - (1 - FATOR_TEMP_NA_BORDA) * abs(otimo - temp) / abs(otimo - borda), 4)


def _proxima(t):
    return (datetime.fromisoformat(t) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:00")


def horas_em_ordem(horas):
    """{t: [temp, ur, chuva, ...]} -> lista continua de (t, valores ou None) do 1o ao ultimo t."""
    if not horas:
        return []
    chaves = sorted(horas)
    t, fim, seq = chaves[0][:13] + ":00", chaves[-1][:13] + ":00", []
    normal = {k[:13] + ":00": v for k, v in horas.items()}
    while t <= fim:
        seq.append((t, normal.get(t)))
        t = _proxima(t)
    return seq


def detectar(modelo, horas, agora):
    """Lista de eventos {inicio, fim, duracao_h, temp_media, ur_media, chuva_mm, severidade, origem}. `agora` =
    hora local atual: evento com alguma hora >= agora e' 'previsto'."""
    tolerancia = int(modelo.get("tolerancia_interrupcao_h") or 0)
    minimo = modelo["molhamento_min_h"]
    eventos, atual, buraco = [], None, 0

    def fechar():
        if atual and len(atual) >= minimo and minimo > 0:
            temps = [v[0] for _, v in atual]
            urs = [v[1] for _, v in atual]
            temp_media = sum(temps) / len(temps)
            sev = min(SEVERIDADE_MAXIMA, len(atual) / minimo * fator_temperatura(modelo, temp_media))
            eventos.append({
                "inicio": atual[0][0], "fim": atual[-1][0], "duracao_h": float(len(atual)),
                "temp_media": round(temp_media, 2), "ur_media": round(sum(urs) / len(urs), 2),
                "chuva_mm": round(sum((v[2] or 0) for _, v in atual), 2), "severidade": round(sev, 3),
                "origem": "previsto" if atual[-1][0] >= agora else "observado",
            })

    for t, v in horas_em_ordem(horas):
        if v is not None and hora_favoravel(modelo, v[0], v[1], v[2] if len(v) > 2 else 0):
            if atual is None:
                atual = []
            atual.append((t, v))
            buraco = 0
        elif atual:
            buraco += 1
            if buraco > tolerancia:
                fechar()
                atual, buraco = None, 0
    fechar()
    return eventos


def horas_favoraveis_por_dia(modelo, horas):
    por_dia = {}
    for t, v in horas.items():
        dia = por_dia.setdefault(t[:10], [0, 0])
        if v and v[0] is not None:
            dia[1] += 1
            if hora_favoravel(modelo, v[0], v[1], v[2] if len(v) > 2 else 0):
                dia[0] += 1
    return por_dia  # {dia: [favoraveis, horas com temperatura]}
