"""Analises do motor (pedido do Alan, 10/12/2026). Sem registro de campo, o que se observa de verdade e' o esporo
do BioScout: o motor acerta se, depois de um dia de risco, a concentracao SOBE nos dias seguintes. Com registro de
campo, compara o que foi visto na lavoura com o IIH dos 14 dias antes."""
from datetime import date, timedelta

DIAS_RESPOSTA = 7       # olha os esporos nos 7 dias depois
DIAS_MINIMOS = 4        # com leitura em pelo menos 4 deles
FATOR_SUBIDA = 1.5      # media de 3 dias 50% maior (e +1 esporo/m3) que a do dia
DIAS_CAMPO = 14         # registro de campo: IIH dos 14 dias antes
FAIXAS = ("Baixo", "Médio", "Alto", "Muito alto")
ORDEM_FAIXA = {f: i for i, f in enumerate(FAIXAS)}


def _mais(d, n):
    return (date.fromisoformat(d) + timedelta(days=n)).isoformat()


def _conta():
    return {"dias": 0, "subiu": 0, "perigo": 0}


def _somar(grupo, subiu, perigo):
    grupo["dias"] += 1
    grupo["subiu"] += subiu
    grupo["perigo"] += perigo


def _pct(grupo, chave):
    return round(100 * grupo[chave] / grupo["dias"]) if grupo["dias"] else None


def validacao_por_esporos(indices, inoculo):
    """`indices` / `inoculo` = linhas de fito_indice_diario / fito_inoculo_diario (uma ou varias fazendas e
    doencas). Devolve {"faixas": [{faixa, dias, subiu_pct, perigo_pct}], "eventos": [{grupo, ...}], "todos": {...},
    "pares": n}: em cada dia com leitura de esporos (ou IDW), se a media de 3 dias subiu e se apareceu Perigo nos
    DIAS_RESPOSTA dias seguintes -- por faixa do IIH do dia e por dia com/sem evento favoravel (so' clima)."""
    por_par = {}
    for l in inoculo:
        if l.get("origem") != "sem_leitura" and l.get("media_3d") is not None:
            por_par.setdefault((l["site_name"], l["doenca_en"]), {})[l["data"]] = l
    faixas = {f: _conta() for f in FAIXAS}
    eventos = {"com": _conta(), "sem": _conta()}
    todos, pares = _conta(), set()
    for i in indices:
        serie = por_par.get((i["site_name"], i["doenca_en"]))
        hoje = serie.get(i["data"]) if serie else None
        if not hoje:
            continue
        proximos = [serie[d] for d in (_mais(i["data"], k) for k in range(1, DIAS_RESPOSTA + 1)) if d in serie]
        if len(proximos) < DIAS_MINIMOS:
            continue
        base = hoje["media_3d"] or 0
        subiu = int(any(p["media_3d"] >= max(base * FATOR_SUBIDA, base + 1) for p in proximos))
        perigo = int(any(p.get("status_bioscout") == "Perigo" for p in proximos))
        pares.add((i["site_name"], i["doenca_en"]))
        _somar(todos, subiu, perigo)
        if i.get("iih_faixa") in faixas:
            _somar(faixas[i["iih_faixa"]], subiu, perigo)
        _somar(eventos["com" if (i.get("severidade_dia") or 0) > 0 else "sem"], subiu, perigo)

    def linha(nome, g):
        return {"nome": nome, "dias": g["dias"], "subiu_pct": _pct(g, "subiu"), "perigo_pct": _pct(g, "perigo")}
    return {"faixas": [linha(f, faixas[f]) for f in FAIXAS],
            "eventos": [linha("Dia com evento favorável (clima)", eventos["com"]),
                        linha("Dia sem evento", eventos["sem"])],
            "todos": linha("Todos os dias", todos), "pares": len(pares)}


def validacao_campo(registros, indices):
    """Cada registro de campo x o maior IIH da fazenda/doenca nos DIAS_CAMPO dias antes (alerta = Médio ou mais).
    Devolve {"linhas": [registro + iih_max, faixa_max, alerta, resultado], "acertos", "total", "tabela"}."""
    por_par = {}
    for i in indices:
        por_par.setdefault((i["site_name"], i["doenca_en"]), {})[i["data"]] = i
    tabela = {"acerto_presente": 0, "perdeu": 0, "alarme": 0, "acerto_ausente": 0, "sem_indice": 0}
    linhas = []
    for r in registros:
        serie = por_par.get((r["site_name"], r["doenca_en"])) or {}
        janela = [serie[d] for d in (_mais(r["data"], -k) for k in range(DIAS_CAMPO + 1)) if d in serie]
        com_iih = [j for j in janela if j.get("iih") is not None]
        if not com_iih:
            resultado = "sem_indice"
            maior = None
        else:
            maior = max(com_iih, key=lambda j: j["iih"])
            alerta = ORDEM_FAIXA.get(maior.get("iih_faixa"), 0) >= 1
            if r["presente"]:
                resultado = "acerto_presente" if alerta else "perdeu"
            else:
                resultado = "alarme" if alerta else "acerto_ausente"
        tabela[resultado] += 1
        linhas.append({**r, "iih_max": maior["iih"] if maior else None,
                       "faixa_max": maior.get("iih_faixa") if maior else None, "resultado": resultado})
    avaliados = len(registros) - tabela["sem_indice"]
    acertos = tabela["acerto_presente"] + tabela["acerto_ausente"]
    return {"linhas": linhas, "tabela": tabela, "avaliados": avaliados,
            "acerto_pct": round(100 * acertos / avaliados) if avaliados else None}
