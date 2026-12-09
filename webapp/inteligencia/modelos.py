"""Campos do modelo de doenca (tela "Inteligência Fitossanitária" do Master) e a conferencia dos valores."""

# (campo, rotulo, unidade, etapa em que passa a ser usado)
CAMPOS = (
    ("temp_min", "Temperatura mínima", "°C", "E3"),
    ("temp_otima_min", "Temperatura ótima — de", "°C", "E3"),
    ("temp_otima_max", "Temperatura ótima — até", "°C", "E3"),
    ("temp_max", "Temperatura máxima", "°C", "E3"),
    ("ur_min", "Umidade relativa que conta como molhamento", "%", "E3"),
    ("chuva_molha_mm", "Chuva na hora que conta como molhamento", "mm", "E3"),
    ("molhamento_min_h", "Molhamento mínimo para infecção", "h", "E3"),
    ("tolerancia_interrupcao_h", "Interrupção que não quebra o molhamento", "h", "E3"),
    ("janela_iih_dias", "Janela do IIH", "dias", "E3"),
    ("decaimento_iih", "Decaimento do IIH por dia (0 a 1)", "", "E3"),
    ("residual_padrao_dias", "Residual padrão do fungicida", "dias", "E5"),
    ("chuva_lavagem_mm", "Chuva que lava a aplicação", "mm", "E5"),
)
GRUPOS = (
    ("Condições de infecção", ("temp_min", "temp_otima_min", "temp_otima_max", "temp_max", "ur_min",
                               "chuva_molha_mm", "molhamento_min_h", "tolerancia_interrupcao_h")),
    ("Índices", ("janela_iih_dias", "decaimento_iih")),
    ("Proteção da cultura", ("residual_padrao_dias", "chuva_lavagem_mm")),
)
_LIMITES = {
    "temp_min": (-10, 50), "temp_otima_min": (-10, 50), "temp_otima_max": (-10, 50), "temp_max": (-10, 50),
    "ur_min": (0, 100), "chuva_molha_mm": (0, 50), "molhamento_min_h": (0, 72), "tolerancia_interrupcao_h": (0, 24),
    "janela_iih_dias": (1, 60), "decaimento_iih": (0, 1), "residual_padrao_dias": (0, 60), "chuva_lavagem_mm": (0, 200),
}
ROTULOS = {c[0]: c[1] for c in CAMPOS}


def _numero(texto):
    texto = (texto or "").strip().replace(",", ".")
    if not texto:
        return None
    return float(texto)


def ler_formulario(form, culturas_validas, atual=None):
    """(campos, erro) a partir do formulario. Vazio = sem valor (pendente). Confere faixa de cada campo e a
    ordem das temperaturas (campo que nao veio no formulario vale o gravado em `atual`)."""
    campos = {}
    for campo, (minimo, maximo) in _LIMITES.items():
        if campo not in form:
            continue
        try:
            valor = _numero(form.get(campo))
        except ValueError:
            return None, f"{ROTULOS[campo]}: digite um número."
        if valor is not None and not (minimo <= valor <= maximo):
            return None, f"{ROTULOS[campo]}: use um valor entre {minimo:g} e {maximo:g}."
        campos[campo] = valor
    temps = [campos[c] if c in campos else (atual or {}).get(c)
             for c in ("temp_min", "temp_otima_min", "temp_otima_max", "temp_max")]
    preenchidas = [t for t in temps if t is not None]
    if preenchidas != sorted(preenchidas):
        return None, "As temperaturas precisam estar em ordem: mínima ≤ ótima de ≤ ótima até ≤ máxima."
    if "agua_livre_inibe_enviado" in form:
        campos["agua_livre_inibe"] = 1 if form.get("agua_livre_inibe") else 0
    if "culturas_enviado" in form:
        campos["culturas"] = [c for c in form.getlist("culturas") if c in culturas_validas]
    for campo in ("fonte_cientifica", "observacao"):
        if campo in form:
            campos[campo] = (form.get(campo) or "").strip()
    return campos, None
