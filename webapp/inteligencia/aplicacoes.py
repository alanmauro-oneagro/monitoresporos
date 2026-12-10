"""Aplicacoes da aba Manejos lidas pelo motor (E5, decisao do Alan em 10/12/2026: a tela nao muda; o motor le o que
ja' esta' la', sem copiar pra outra tabela). Cada linha de "Dados de Aplicações" vira uma aplicacao com data real:
data escrita ("17/11/2026") ou "25DAP" + a data de plantio do mesmo talhao (Dados de Plantio da mesma safra). O que
nao der pra converter volta com o motivo, pra completar em Manejos."""
import re
import unicodedata

import models

_DAP = re.compile(r"^\s*(?:(\d{1,3})\s*-?\s*DAP|DAP\s*-?\s*(\d{1,3}))\s*$", re.IGNORECASE)


def _talhao(texto):
    t = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", t))


def _somar_dias(iso, dias):
    from datetime import date, timedelta
    return (date.fromisoformat(iso) + timedelta(days=dias)).isoformat()


def converter(aplicacoes_por_safra, plantio_por_safra):
    """(convertidas, nao_convertidas). convertidas = [{data, safra, talhao, tipos, quimicos, biologicos, origem_texto,
    dap}]; nao_convertidas = [{safra, talhao, origem_texto, quimicos, biologicos, motivo}]. Linha vazia e' ignorada."""
    convertidas, falhas = [], []
    for safra, linhas in (aplicacoes_por_safra or {}).items():
        plantios = [(p, models.parse_data_flexivel(p.get("data_plantio") or "")) for p in (plantio_por_safra or {}).get(safra, [])]
        datas_plantio = {d for _p, d in plantios if d}
        for l in linhas:
            texto = (l.get("data_aplicacao") or "").strip()
            quimicos = models.em_uma_linha(l.get("fungicidas_quimicos") or "").strip()
            biologicos = models.em_uma_linha(l.get("fungicidas_biologicos") or "").strip()
            talhao = (l.get("talhao") or "").strip()
            if not (texto or quimicos or biologicos):
                continue
            base = {"safra": safra, "talhao": talhao, "origem_texto": texto, "quimicos": quimicos,
                    "biologicos": biologicos}
            tipos = [t for t, v in (("quimico", quimicos), ("biologico", biologicos)) if v]
            if not tipos:
                falhas.append({**base, "motivo": "sem fungicida químico nem biológico"})
                continue
            data, dap = models.parse_data_flexivel(texto), None
            if not data:
                m = _DAP.match(texto)
                if not m:
                    falhas.append({**base, "motivo": "data não reconhecida (use dd/mm/aaaa ou 25DAP)" if texto
                                   else "sem data"})
                    continue
                dap = int(m.group(1) or m.group(2))
                do_talhao = {d for p, d in plantios if d and talhao and _talhao(p.get("talhao")) == _talhao(talhao)}
                candidatas = do_talhao or (datas_plantio if len(datas_plantio) == 1 else set())
                if len(candidatas) != 1:
                    falhas.append({**base, "motivo": "sem data de plantio deste talhão em Dados de Plantio" if not datas_plantio
                                   else "mais de uma data de plantio: informe o talhão igual ao de Dados de Plantio"})
                    continue
                data = _somar_dias(next(iter(candidatas)), dap)
            convertidas.append({**base, "data": data, "tipos": tipos, "dap": dap})
    convertidas.sort(key=lambda a: a["data"])
    return convertidas, falhas


def todas():
    """{site: (convertidas, nao_convertidas)} de todas as fazendas com aplicacao em Manejos."""
    aplicacoes, plantio = models.get_all_farm_aplicacoes(), models.get_all_farm_plantio()
    return {site: converter(por_safra, plantio.get(site, {})) for site, por_safra in aplicacoes.items()}
