"""Clima historico da Inteligencia (pedido do Alan, 10/12/2026): o arquivo de clima do site so' tem as horas desde
a 1a busca de cada ponto (~3 meses antes), mas os esporos do BioScout vem desde 10/2025. Busca na base de arquivo
da Open-Meteo os dias que faltam de cada ponto Open-Meteo, de INICIO_HISTORICO ate' o 1o dia guardado, em lotes de
31 dias, respeitando o limite diario (`weather_forecast.LIMITE_ARQUIVO`). Grava em `fito_clima_horario` so' o que o
arquivo de clima nao tem (sem duplicar)."""
from datetime import date, timedelta

import models
import weather_forecast

from .inoculo import INICIO_HISTORICO

ATRASO_DIAS = 6  # a base de arquivo ainda nao tem os ultimos ~5 dias
DIAS_LOTE = 31
FONTE = "Open-Meteo (arquivo)"
FALHAS_SEGUIDAS_PARA_PARAR = 3


def faltando(pontos, hoje):
    """{ponto_chave: [dias que faltam]} dos pontos Open-Meteo, de INICIO_HISTORICO ate' o dia antes do 1o guardado
    no arquivo de clima (e no maximo hoje - ATRASO_DIAS)."""
    ja = models.fito_dias_clima_horario()
    limite = date.fromisoformat(hoje) - timedelta(days=ATRASO_DIAS)
    resultado = {}
    for chave, p in pontos.items():
        if p.get("tipo") != "open_meteo":
            continue
        horas, _hoje, _fonte = weather_forecast.horas_guardadas("pontos", p["store_chave"])
        fim = min(limite, date.fromisoformat(min(horas)[:10]) - timedelta(days=1)) if horas else limite
        guardados = ja.get(chave, set())
        dia, dias = date.fromisoformat(INICIO_HISTORICO), []
        while dia <= fim:
            if dia.isoformat() not in guardados:
                dias.append(dia.isoformat())
            dia += timedelta(days=1)
        resultado[chave] = dias
    return resultado


def _lotes(dias):
    """Dias seguidos em lotes de no maximo DIAS_LOTE: [(inicio, fim)]."""
    lotes = []
    for d in dias:
        if lotes and (date.fromisoformat(d) - date.fromisoformat(lotes[-1][1])).days == 1 \
                and (date.fromisoformat(d) - date.fromisoformat(lotes[-1][0])).days < DIAS_LOTE:
            lotes[-1][1] = d
        else:
            lotes.append([d, d])
    return [tuple(l) for l in lotes]


def buscar(pontos, hoje, progresso=None):
    """Busca o que falta. Devolve {clima_historico_dias, clima_historico_faltam, clima_historico_cota} e a lista
    de erros."""
    pendentes = faltando(pontos, hoje)
    tarefas = [(chave, ini, fim) for chave, dias in pendentes.items() for ini, fim in _lotes(dias)]
    gravados, erros, falhas, cota = 0, [], 0, False
    feitos = set()
    for i, (chave, ini, fim) in enumerate(tarefas, 1):
        p = pontos[chave]
        try:
            horas = weather_forecast.buscar_arquivo(p["lat"], p["lon"], ini, fim)
            falhas = 0
        except weather_forecast.CotaEsgotada:
            cota = True
            break
        except Exception as exc:
            erros.append(f"clima histórico {chave} {ini}..{fim}: {str(exc)[:150]}")
            falhas += 1
            if falhas >= FALHAS_SEGUIDAS_PARA_PARAR:
                break
            continue
        validas = {t: v for t, v in horas.items() if v and v[0] is not None and v[1] is not None}
        gravados += models.fito_gravar_clima_horario(chave, validas, FONTE)
        feitos.add((chave, ini))
        if progresso:
            progresso(i / len(tarefas))
    restantes = sum(len(d) for d in faltando(pontos, hoje).values()) if tarefas else 0
    return {"clima_historico_dias": gravados, "clima_historico_faltam": restantes,
            "clima_historico_cota": cota}, erros
