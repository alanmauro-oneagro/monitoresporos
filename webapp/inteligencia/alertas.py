"""Alertas inteligentes (E6). Regras sobre os indices ja' gravados (IIH, IRF, protecao, inoculo, eventos), avaliadas
dia a dia so' com o banco -- nenhuma conta nova de clima. A deduplicacao (o mesmo alerta nao repete enquanto a
condicao continua; reabre se piorar) fica em `models.fito_aplicar_alertas`. 1a fase (decisao P8 do Alan, 10/12/2026):
so' na tela Inteligência, Master, modo sombra."""
from datetime import date, timedelta

GRAVIDADES = (("alta", "Alta"), ("media", "Média"), ("baixa", "Baixa"))
ORDEM_GRAVIDADE = {"alta": 0, "media": 1, "baixa": 2}
_NIVEL_FAIXA = {"Baixo": 0, "Médio": 1, "Alto": 2, "Muito alto": 3}
_NIVEL_STATUS = {"Normal": 0, "Atencao": 1, "Perigo": 2}
_NOME_STATUS = {"Normal": "Normal", "Atencao": "Atenção", "Perigo": "Perigo"}

# Regras iniciais (provisorias, P4). `parametros` editaveis na tela; (rotulo, minimo, maximo, e' fracao 0-1).
REGRAS_PADRAO = (
    {"codigo": "preparar_aplicacao", "titulo": "Preparar aplicação", "gravidade": "alta", "tecnico": 0,
     "parametros": {"irf_min": 50, "protecao_max": 0.3},
     "descricao": "Algum dos próximos 5 dias com IRF de {irf_min} ou mais e a lavoura com menos de {protecao_max} de proteção."},
    {"codigo": "infeccao_latente", "titulo": "Vistoriar: possível infecção latente", "gravidade": "alta", "tecnico": 0,
     "parametros": {"severidade_min": 1, "dias_evento": 3, "iih_min": 50},
     "descricao": "Evento favorável com severidade de {severidade_min} ou mais (molhamento completo) nos últimos {dias_evento} dias e IIH de {iih_min} ou mais."},
    {"codigo": "inoculo_crescente", "titulo": "Inóculo crescente", "gravidade": "media", "tecnico": 0,
     "parametros": {"dias": 3},
     "descricao": "Esporos subindo (média de 3 dias acima da de 7) por {dias} dias seguidos."},
    {"codigo": "protecao_acabando", "titulo": "Proteção acabando", "gravidade": "media", "tecnico": 0,
     "parametros": {"dias": 3, "protecao_fim": 0.2, "irf_min": 25},
     "descricao": "Lavoura protegida hoje, proteção abaixo de {protecao_fim} em até {dias} dias e, a partir daí, algum dia da previsão com IRF de {irf_min} ou mais."},
    {"codigo": "falta_dado", "titulo": "Falta de dado", "gravidade": "baixa", "tecnico": 1,
     "parametros": {"dias_sem_leitura": 7},
     "descricao": "Alerta técnico (só equipe): fazenda sem leitura do BioScout há {dias_sem_leitura} dias ou mais, ou clima do dia vindo da reserva porque a estação oficial não mandou."},
)
PARAMETROS = {
    "irf_min": ("IRF mínimo", 0, 100, False),
    "iih_min": ("IIH mínimo", 0, 100, False),
    "protecao_max": ("Proteção abaixo de", 0, 1, True),
    "protecao_fim": ("Proteção que conta como acabada", 0, 1, True),
    "severidade_min": ("Severidade mínima do evento", 0, 3, False),
    "dias_evento": ("Evento nos últimos (dias)", 1, 14, False),
    "dias": ("Dias", 1, 10, False),
    "dias_sem_leitura": ("Dias sem leitura", 1, 60, False),
}


def descricao(regra):
    texto = regra.get("descricao") or ""
    for chave, valor in (regra.get("parametros") or {}).items():
        fracao = PARAMETROS.get(chave, (None, 0, 0, False))[3]
        texto = texto.replace("{" + chave + "}", f"{valor * 100:.0f}%" if fracao else f"{valor:g}")
    return texto


def _dm(dia):
    return f"{dia[8:10]}/{dia[5:7]}"


def _menos(dia, n):
    return (date.fromisoformat(dia) - timedelta(days=n)).isoformat()


def _alerta(regra, site, doenca, mensagem, nivel, dados):
    return {"site_name": site, "doenca_en": doenca, "regra_codigo": regra["codigo"], "gravidade": regra["gravidade"],
            "tecnico": regra.get("tecnico", 0), "mensagem": mensagem, "nivel": nivel, "dados": dados}


def _preparar_aplicacao(regra, dia, site, doenca, d):
    p = regra["parametros"]
    alvos = [x for x in d["previsao"].get((site, doenca, dia), [])
             if (x["irf"] or 0) >= p["irf_min"] and (x["protecao"] or 0) < p["protecao_max"]]
    if not alvos:
        return None
    pior = max(alvos, key=lambda x: x["irf"])
    msg = (f"IRF {pior['irf']:.0f} ({pior['irf_faixa']}) em {_dm(pior['data_alvo'])} com "
           f"{(pior['protecao'] or 0) * 100:.0f}% de proteção. Preparar aplicação.")
    return _alerta(regra, site, doenca, msg, _NIVEL_FAIXA.get(pior["irf_faixa"], 0),
                   {"irf": pior["irf"], "data_alvo": pior["data_alvo"], "protecao": pior["protecao"],
                    "dias": [x["data_alvo"] for x in alvos]})


def _infeccao_latente(regra, dia, site, doenca, d):
    p = regra["parametros"]
    indice = d["indices"].get((site, doenca), {}).get(dia) or {}
    if (indice.get("iih") or 0) < p["iih_min"]:
        return None
    desde = _menos(dia, int(p["dias_evento"]) - 1)
    eventos = [e for e in d["eventos"].get((site, doenca), [])
               if desde <= e["fim"][:10] <= dia and (e["severidade"] or 0) >= p["severidade_min"]]
    if not eventos:
        return None
    e = max(eventos, key=lambda x: x["fim"])
    msg = (f"Evento de {e['duracao_h'] or 0:.0f} h favorável à infecção terminou em {_dm(e['fim'][:10])} e o IIH está em "
           f"{indice['iih']:.0f} ({indice['iih_faixa']}). Vistoriar: possível infecção latente.")
    return _alerta(regra, site, doenca, msg, _NIVEL_FAIXA.get(indice["iih_faixa"], 0),
                   {"iih": indice["iih"], "evento_inicio": e["inicio"], "evento_fim": e["fim"],
                    "duracao_h": e["duracao_h"], "severidade": e["severidade"]})


def _inoculo_crescente(regra, dia, site, doenca, d):
    n = int(regra["parametros"]["dias"])
    serie = d["inoculo"].get((site, doenca), {})
    linhas = [serie.get(_menos(dia, k)) for k in range(n)]
    if not all(l and l["tendencia"] == "subindo" for l in linhas):
        return None
    hoje = linhas[0]
    status = next((l["status_bioscout"] for l in linhas if l["status_bioscout"]), None)
    msg = (f"Esporos subindo há {n} dias seguidos ou mais (média de 3 dias {hoje['media_3d']:g}/m³, "
           f"de 7 dias {hoje['media_7d']:g}/m³){f'; última leitura: {_NOME_STATUS.get(status, status)}' if status else ''}.")
    return _alerta(regra, site, doenca, msg, _NIVEL_STATUS.get(status, 0),
                   {"media_3d": hoje["media_3d"], "media_7d": hoje["media_7d"], "status": status})


def _protecao_acabando(regra, dia, site, doenca, d):
    p = regra["parametros"]
    indice = d["indices"].get((site, doenca), {}).get(dia) or {}
    if not (indice.get("protecao") or 0) > 0:
        return None
    previsao = sorted(d["previsao"].get((site, doenca, dia), []), key=lambda x: x["data_alvo"])
    fim = next((x for x in previsao if x["dias_a_frente"] <= p["dias"] and (x["protecao"] or 0) < p["protecao_fim"]),
               None)
    if fim is None:
        return None
    risco = [x for x in previsao if x["data_alvo"] >= fim["data_alvo"] and (x["irf"] or 0) >= p["irf_min"]]
    if not risco:
        return None
    pior = max(risco, key=lambda x: x["irf"])
    msg = (f"Proteção de hoje ({indice['protecao'] * 100:.0f}%) acaba em {fim['dias_a_frente']} dia(s) "
           f"({_dm(fim['data_alvo'])}) e a previsão tem IRF {pior['irf']:.0f} ({pior['irf_faixa']}) em {_dm(pior['data_alvo'])}.")
    return _alerta(regra, site, doenca, msg, 0,
                   {"protecao": indice["protecao"], "fim": fim["data_alvo"], "irf": pior["irf"],
                    "data_alvo": pior["data_alvo"]})


def _falta_dado(regra, dia, site, d, principal):
    """Um por fazenda (doenca vazia)."""
    p = regra["parametros"]
    motivos, nivel, dados = [], 0, {}
    sem = [l["dias_sem_leitura"] for (s, _doenca), serie in d["inoculo"].items() if s == site
           for l in [serie.get(dia)] if l and l["dias_sem_leitura"] is not None]
    if sem and min(sem) >= p["dias_sem_leitura"]:
        dias = min(sem)
        motivos.append(f"sem leitura do BioScout há {dias} dias")
        nivel = 1 if dias < 14 else 2 if dias < 30 else 3
        dados["dias_sem_leitura"] = dias
    if principal and principal.startswith("estacao:"):
        qualidade = next((serie[dia]["qualidade"] for (s, _doenca), serie in d["indices"].items()
                          if s == site and dia in serie), None) or {}
        if qualidade.get("principal") == 0 and (qualidade.get("reserva") or 0) > 0:
            motivos.append("clima do dia veio da reserva (Open-Meteo): a estação oficial não mandou")
            dados["clima_reserva"] = True
    if not motivos:
        return None
    return _alerta(regra, site, "", "Falta de dado: " + "; ".join(motivos) + ".", nivel, dados)


_POR_DOENCA = {"preparar_aplicacao": _preparar_aplicacao, "infeccao_latente": _infeccao_latente,
               "inoculo_crescente": _inoculo_crescente, "protecao_acabando": _protecao_acabando}


def avaliar(dia, regras, dados, principais):
    """Alertas do dia. `dados` = `models.fito_dados_alertas`; `principais` = {fazenda: ponto principal de clima}."""
    ativas = [r for r in regras if r["ativo"]]
    alertas = []
    pares = sorted({k for k, serie in dados["indices"].items() if dia in serie}
                   | {k for k, serie in dados["inoculo"].items() if dia in serie})
    for regra in ativas:
        funcao = _POR_DOENCA.get(regra["codigo"])
        if funcao:
            alertas += [a for site, doenca in pares for a in [funcao(regra, dia, site, doenca, dados)] if a]
        elif regra["codigo"] == "falta_dado":
            for site in sorted({s for s, _doenca in pares}):
                a = _falta_dado(regra, dia, site, dados, principais.get(site))
                if a:
                    alertas.append(a)
    return alertas
