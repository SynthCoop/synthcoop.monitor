#!/usr/bin/env python3
"""
Coletor de apreensões de drogas sintéticas e precursores químicos (PF, PRF, Receita Federal).

Ciclo: descobrir notícias -> filtro barato por palavras-chave -> ler só as candidatas
-> extrair campos (Claude API; heurística se não houver chave) -> normalizar
-> deduplicar contra a base -> gravar JSON/CSV no formato do painel + relatório.

Uso:
  python coleta.py                      # incremental (desde a última execução, com 3 dias de folga)
  python coleta.py --desde 2026-01-01   # carga retrospectiva
  python coleta.py --fontes pf,prf      # só algumas fontes
  python coleta.py --sem-llm            # sem API (extração heurística, tudo marcado para revisão)
  python coleta.py --seco               # não grava nada, só relata
  python coleta.py --so-links           # sem custo: só descobre e filtra; acumula em links/pendentes.md
  python coleta.py --limpar-pendentes   # arquiva a lista de pendentes já processada
"""
from __future__ import annotations

import argparse
import csv
import difflib
import json
import logging
import os
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote_plus, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    import trafilatura  # extração de texto mais limpa (opcional)
except ImportError:
    trafilatura = None
try:
    import anthropic  # extração estruturada (recomendado)
except ImportError:
    anthropic = None

# ----------------------------------------------------------------------------- configuração
BASE = Path(__file__).resolve().parent
ARQ_BASE = BASE / "dados" / "apreensoes.json"
ARQ_CSV = BASE / "dados" / "apreensoes.csv"
ARQ_ESTADO = BASE / "dados" / "estado.json"
DIR_REL = BASE / "relatorios"
DIR_LINKS = BASE / "links"
PEND_JSON = DIR_LINKS / "pendentes.json"
PEND_MD = DIR_LINKS / "pendentes.md"
EXTRA_JSON = DIR_LINKS / "fontes_extras.json"
ARQ_LABS = BASE / "dados" / "laboratorios.json"               # base de laboratórios (espaço à parte)
PEND_LABS_JSON = DIR_LINKS / "laboratorios_pendentes.json"
PEND_LABS_MD = DIR_LINKS / "laboratorios_pendentes.md"   # {evento_id: [{url, titulo, fonte}]} para casos já no painel
MAX_COMPLEMENTAR = 25                           # buscas complementares por execução
ARQ_IBGE = BASE / "dados" / "municipios_ibge.json"          # cache da tabela oficial de municípios (API do IBGE)
ARQ_MAPA_MUN = BASE / "dados" / "municipios_mapa.json"      # nome na base -> nome oficial e código IBGE
URL_IBGE = "https://servicodados.ibge.gov.br/api/v1/localidades/municipios?view=nivelado"
DATA_FIM: date | None = None                                 # --ate: limite final da coleta (cargas retroativas)
MAX_FALHAS_HOST = 3                                          # após 3 conexões recusadas seguidas, o site é pulado
PAUSA_ESPECIAL = {"api.gdeltproject.org": 5.5}              # GDELT pede no máx. 1 consulta a cada 5 s

MODELO = os.getenv("MODELO_CLAUDE", "claude-haiku-5-5")
DATA_MINIMA = date(2026, 1, 1)          # escopo do painel
FOLGA_DIAS = 3                          # sobreposição entre execuções
MAX_TEXTO = 12000                       # caracteres enviados por notícia
PAUSA_HOST = 0.6                        # segundos entre requisições ao mesmo host
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36 coletor-apreensoes/1.0")

PF, PRF, RF = "Polícia Federal", "Polícia Rodoviária Federal", "Receita Federal"
INSTITUICOES = (PF, PRF, RF)
NI = "Não informado"
MODAIS = ("Rodovia", "Aeroporto", "Porto", "Remessa postal", "Fronteira terrestre", "Outro")

# categoria -> (classe, regex de detecção). (?-i:...) = sigla só em maiúsculas.
SUBSTANCIAS = {
    # --- drogas sintéticas
    "Ecstasy/MDMA": ("Droga sintética",               # MD em cristal conta junto com MDMA/ecstasy
                     r"ecstasy|[êe]xtase|\bmdma\b|metilenodioxi|(?-i:\bMDA?\b)(?=[^.]{0,80}(?:comprimid|droga|ecstasy|sint[ée]tic|cristal|\bgramas?\b|apreen))"
                     r"|\bmd\b\s+(?:em\s+)?cristal|cristais?\s+de\s+md\b"),
    "Metanfetamina": ("Droga sintética", r"metanfetamina|crystal meth"),
    "Anfetamina (rebite)": ("Droga sintética", r"anfetamina|rebite|femproporex|anfepramona"),
    "LSD": ("Droga sintética", r"\blsd\b|[áa]cido lis[ée]rgico|micropontos?"),
    "Selos de composição indefinida": ("Droga sintética",
                                       r"selos?\s+(?:de\s+|com\s+)?(?:lsd|alucin[óo]gen|[áa]cido|droga|sint[ée]tic|psicod[ée]lic|entorpecent)"
                                       r"|selos?\s+(?:impregnad|de\s+papel)|cartelas?\s+de\s+selos|blotters?"),
    "Cetamina": ("Droga sintética", r"cetamina|ketamina"),
    "GHB": ("Droga sintética", r"\bghb\b|\bgbl\b|gama-?hidroxibut"),
    "2C-B / tusi": ("Droga sintética", r"\b2c-?b\b|\btus[ie]\b|tusibi|coca[íi]na\s+rosa"),
    "Catinonas sintéticas": ("Droga sintética", r"catinonas?|mefedrona|metilona|eutilona|alfa-?pvp|\bflakka\b|sais\s+de\s+banho"),
    "Canabinoides sintéticos": ("Droga sintética",     # K9 só como droga: "equipe/cão K9" é a unidade de cães farejadores
                                r"canabin[óo]ides?\s+sint[ée]tic|maconha\s+sint[ée]tica|\bspice\b|(?-i:\bK[24]\b)"
                                r"|drogas?\s+(?:k9|k2|k4|k)\b|\bk9\s+(?:sint[ée]tic|drog)|pap[ée]is?\s+(?:impregnad|embebid|com\s+droga)"),
    "Opioides sintéticos": ("Droga sintética", r"fentan[iy]l|carfentanil|nitazenos?|isotonitazen|metonitazen|tramadol"),
    "DMT": ("Droga sintética", r"\bdmt\b|dimetiltriptamina"),
    "Benzodiazepínicos": ("Droga sintética", r"benzodiazep[íi]nic|clonazepam|alprazolam|flunitrazepam|\bdiazepam|\brivotril\b"),
    "Outras sintéticas": ("Droga sintética", r"drogas?\s+sint[ée]ticas?|novas?\s+subst[âa]ncias?\s+psicoativas|\bnbome\b|25[bic]-?nbome"),
    # --- precursores químicos
    "Acetato de etila": ("Precursor químico", r"acetato de etila"),
    "Helional": ("Precursor químico", r"helional"),
    "Safrol": ("Precursor químico", r"safrol"),
    "Efedrina/pseudoefedrina": ("Precursor químico", r"efedrina"),
    "P2P/BMK/PMK": ("Precursor químico", r"fenilacetona|fenil-?2-?propanona|\bp2p\b|\bbmk\b|\bpmk\b|glicidato"),
    "Piperonal": ("Precursor químico", r"piperonal"),
    "Anidrido acético": ("Precursor químico", r"anidrido\s+ac[ée]tico"),
    "Permanganato de potássio": ("Precursor químico", r"permanganato"),
    "Solventes (acetona/tolueno)": ("Precursor químico",   # só em volume de carga, não em uso doméstico
                                    r"(?:toneladas?|litros|tambores|bombonas|tanque)[^.]{0,60}\b(?:acetona|tolueno)\b"
                                    r"|\b(?:acetona|tolueno)\b[^.]{0,60}(?:toneladas?|litros|tambores|bombonas)"),
    "Outro precursor": ("Precursor químico",
                        r"precursor(es)? qu[íi]mico|insumos? qu[íi]micos?|carbonato de c[áa]lcio|[ée]ter et[íi]lico"),
}
RE_SUBST = re.compile("|".join(f"(?:{p})" for _, p in SUBSTANCIAS.values()), re.I)
# "ice" é ambíguo (haxixe/"ice hash" ou metanfetamina): sempre exige conferência manual
RE_ICE = re.compile(r"\bice\b", re.I)
AVISO_ICE = "Conferir: notícia cita \"ice\" (pode ser haxixe, fora do escopo, ou metanfetamina)."
# títulos genéricos ("PRF apreende drogas em ônibus"): só entram se o texto completo citar substância monitorada
RE_GENERICO = re.compile(r"\bdrogas?\b|entorpecentes?|narc[óo]ticos?|subst[âa]ncias?\s+(?:il[íi]citas|entorpecentes|psicoativas)", re.I)
MAX_GENERICAS = 150                     # notícias de título genérico lidas por execução
MAX_SEM_ORGAO = 150                     # notícias com substância no título mas órgão federal só no corpo (lidas por execução)
DIAS_SEMANA = {"segunda": 0, "terca": 1, "quarta": 2, "quinta": 3, "sexta": 4, "sabado": 5, "domingo": 6}
MESES_PT = {m: i for i, m in enumerate("janeiro fevereiro marco abril maio junho julho agosto setembro outubro "
                                       "novembro dezembro".split(), 1)}
RE_ACAO = re.compile(r"apreen|apreend|ret[ée]m|retid|intercept|flagra|prend|pres[oa]s?\b|localiz|encontr|confisc", re.I)
# Manchetes de precursores que não nomeiam o produto: "insumo usado para produzir cocaína", "carga de solvente",
# "produto químico". O nome do produto e o órgão federal costumam aparecer só no corpo da notícia.
RE_PREC_GEN = re.compile(r"insumos?\s+(?:qu[íi]mic|usad|utilizad|para)|produtos?\s+qu[íi]mic|subst[âa]ncias?\s+qu[íi]mic"
                         r"|\bsolventes?\b|precursor(?:es)?\b|\bton[ée]is\b|\btambores\b", re.I)
RE_DESCARTE = re.compile(
    r"incinera|palestra|capacita[çc][ãa]o|semin[áa]rio"
    # balanços e estatísticas (não são apreensões e duplicariam casos já contados)
    r"|balan[çc]o\b|\bem (?:\d+|um|dois|tr[êe]s|quatro|cinco|seis|sete|oito|nove|dez|onze|doze) (?:meses|semanas|anos)\b"
    r"|\bno (?:ano|semestre|trimestre|primeiro semestre|segundo semestre)\b|desde (?:janeiro|o in[íi]cio do ano)"
    r"|\bacumulad[oa]s?\b|\b(?:det[ée]m|detidas?) [\d.,]+ mil pessoas|\bestat[íi]stic", re.I)
# Rebite (anfetamina): só entra com 100 comprimidos ou mais (porte e pequeno tráfico de rebite ficam fora do painel).
# Para LSD, ecstasy, MDA e MDMA o pequeno tráfico continua entrando.
MIN_REBITE = 100
RE_QTD_REBITE = re.compile(r"([\d.]+(?:,\d+)?)\s*(mil\s+)?(?:comprimidos|c[áa]psulas|unidades|p[íi]lulas)", re.I)
RE_CTX_REBITE = re.compile(r"anfetamin|rebite|nob[ée]sio|femproporex|anfepramona", re.I)


def qtd_rebite(texto: str) -> int | None:
    """Maior nº de comprimidos citado perto de anfetamina/rebite (None se não houver número)."""
    achados = []
    for m in RE_QTD_REBITE.finditer(texto or ""):
        janela = texto[max(0, m.start() - 120): m.end() + 120]
        if not RE_CTX_REBITE.search(janela):
            continue
        try:
            v = float(m.group(1).replace(".", "").replace(",", "."))
        except ValueError:
            continue
        achados.append(int(v * 1000 if m.group(2) else v))
    return max(achados) if achados else None


RE_ORGAO = re.compile(r"\bPRF\b|rodovi[áa]ria federal|\bPF\b|pol[íi]cia federal|receita federal|\bFICCO\b|alf[âa]ndega|aduan", re.I)

TERMOS_BUSCA = ["ecstasy", "MDMA", "metanfetamina", "anfetamina", "LSD", "cetamina", "GHB",
                "drogas sintéticas", "acetato de etila", "safrol", "helional", "precursores químicos",
                # escopo ampliado
                "MD cristal", "tusi", "2C-B", "mefedrona", "catinona", "canabinoide sintético", "maconha sintética",
                "droga K", "fentanil", "nitazeno", "tramadol", "DMT", "clonazepam", "benzodiazepínicos",
                "efedrina", "BMK", "piperonal", "anidrido acético", "permanganato de potássio",
                # precursores descritos de forma genérica nas manchetes ("insumo", "produto químico", "solvente")
                "insumo químico", "insumos químicos", "produtos químicos", "acetona", "hidróxido de potássio"]

log = logging.getLogger("coleta")


# ----------------------------------------------------------------------------- utilidades
def sem_acento(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn").lower().strip()


def para_data(s) -> date | None:
    if not s:
        return None
    if isinstance(s, date):
        return s
    s = str(s).strip()
    for rx, fmt in ((r"\d{4}-\d{2}-\d{2}", "%Y-%m-%d"), (r"\d{2}/\d{2}/\d{4}", "%d/%m/%Y")):
        m = re.search(rx, s)
        if m:
            try:
                return datetime.strptime(m.group(0), fmt).date()
            except ValueError:
                pass
    try:
        return parsedate_to_datetime(s).date()
    except (TypeError, ValueError):
        return None


def data_da_url(url: str) -> date | None:
    m = re.search(r"/(20\d{2})/(\d{2})(?:/(\d{2}))?/", url)
    if not m:
        return None
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3) or 1))


def candidata(texto: str, exige_orgao: bool) -> bool:
    """Filtro barato: substância monitorada + verbo de apreensão (+ órgão federal, para imprensa)."""
    if not texto or RE_DESCARTE.search(texto):
        return False
    if not (RE_SUBST.search(texto) and RE_ACAO.search(texto)):
        return False
    return bool(RE_ORGAO.search(texto)) if exige_orgao else True


def candidata_generica(texto: str, exige_orgao: bool) -> bool:
    """Título/resumo fala de "drogas" sem nomear a substância: vale ler o corpo antes de descartar."""
    if not texto or RE_DESCARTE.search(texto) or RE_SUBST.search(texto):
        return False
    if not (RE_GENERICO.search(texto) and RE_ACAO.search(texto)):
        return False
    return bool(RE_ORGAO.search(texto)) if exige_orgao else True


def candidata_corpo(texto: str, exige_orgao: bool) -> bool:
    """Casos em que só o corpo decide (o órgão federal é conferido no texto completo):
    - manchete de precursor sem o nome do produto ("Choque apreende 14,5 t de insumo usado para produzir cocaína");
    - manchete com substância monitorada, mas sem PF/PRF/Receita/FICCO ("Bope apreende 5 mil litros de acetato de etila")."""
    if not texto or RE_DESCARTE.search(texto) or not RE_ACAO.search(texto):
        return False
    if RE_PREC_GEN.search(texto):
        return True
    return bool(RE_SUBST.search(texto)) and exige_orgao and not RE_ORGAO.search(texto)


def data_do_fato(texto: str, data_pub) -> tuple[date | None, str | None]:
    """Procura no texto a data da apreensão e compara com a de publicação.
    Devolve (data encontrada ou None, alerta ou None). Alerta quando a data do texto é futura,
    tem mais de 7 dias de diferença, ou o dia da semana não bate com o número ("domingo (16)")."""
    dp = para_data(data_pub)
    if not texto or not dp:
        return None, None
    t = sem_acento(texto[:5000])

    def montar(dia, mes=None, ano=None):
        try:
            if mes is None:                                # só o dia: mês da publicação ou o anterior
                mes, ano = dp.month, dp.year
                if dia > dp.day:
                    mes, ano = (12, dp.year - 1) if dp.month == 1 else (dp.month - 1, dp.year)
            d = date(ano or dp.year, mes, dia)
            if ano is None and d > dp + timedelta(days=1):
                d = date(d.year - 1, mes, dia)
            return d
        except ValueError:
            return None

    fato, alerta = None, None
    m = re.search(r"\b(segunda|terca|quarta|quinta|sexta|sabado|domingo)(?:-feira)?,?\s*\((\d{1,2})(?:/(\d{1,2}))?\)", t)
    if m:
        fato = montar(int(m.group(2)), int(m.group(3)) if m.group(3) else None)
        if fato and fato.weekday() != DIAS_SEMANA[m.group(1)]:
            alerta = f"texto diz '{m.group(0)}', mas {fato:%d/%m/%Y} não cai nesse dia da semana"
    if not fato:
        m = re.search(r"\b(\d{1,2}) de (" + "|".join(MESES_PT) + r")(?: de (20\d{2}))?\b", t)
        if m:
            fato = montar(int(m.group(1)), MESES_PT[m.group(2)], int(m.group(3)) if m.group(3) else None)
    if not fato:
        m = re.search(r"\((\d{1,2})/(\d{1,2})(?:/(20\d{2}))?\)|\bdia (\d{1,2})/(\d{1,2})(?:/(20\d{2}))?\b", t)
        if m:
            g = [x for x in m.groups() if x is not None]
            fato = montar(int(g[0]), int(g[1]), int(g[2]) if len(g) > 2 else None)
    if fato:
        dif, extra = (dp - fato).days, None
        if dif < -1:
            extra = f"data no texto ({fato:%d/%m/%Y}) é posterior à publicação ({dp:%d/%m/%Y})"
        elif dif > 7:
            extra = f"data no texto ({fato:%d/%m/%Y}) está {dif} dias antes da publicação ({dp:%d/%m/%Y})"
        alerta = "; ".join(x for x in (alerta, extra) if x) or None
    return fato, (f"Conferir data: {alerta}." if alerta else None)


class Http:
    """Sessão com retentativas, timeout e cortesia por host."""

    def __init__(self):
        self.s = requests.Session()
        retry = Retry(total=2, backoff_factor=1.5, status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=("GET",))
        self.s.mount("https://", HTTPAdapter(max_retries=retry))
        self.s.mount("http://", HTTPAdapter(max_retries=retry))
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "pt-BR,pt;q=0.9"})
        self._ultimo: dict[str, float] = {}
        self._falhas: dict[str, int] = {}          # falhas de conexão seguidas por site
        self.bloqueados: set[str] = set()          # sites que recusam a conexão: ignorados até o fim da execução

    def get(self, url: str, **kw) -> requests.Response | None:
        host = urlparse(url).netloc
        if host in self.bloqueados:
            return None
        espera = PAUSA_ESPECIAL.get(host, PAUSA_HOST) - (time.monotonic() - self._ultimo.get(host, 0))
        if espera > 0:
            time.sleep(espera)
        try:
            r = self.s.get(url, timeout=kw.pop("timeout", 25), **kw)
            self._ultimo[host] = time.monotonic()
            self._falhas[host] = 0
            if r.status_code == 200:
                return r
            log.debug("HTTP %s em %s", r.status_code, url)
        except (requests.ConnectionError, requests.Timeout) as e:
            self._ultimo[host] = time.monotonic()
            self._falhas[host] = self._falhas.get(host, 0) + 1
            log.debug("falha em %s: %s", url, e)
            if self._falhas[host] >= MAX_FALHAS_HOST:
                self.bloqueados.add(host)
                log.warning("%s recusou %d conexões seguidas: ignorado nesta execução "
                            "(as notícias desse site ainda chegam pelo Google Notícias/GDELT).", host, MAX_FALHAS_HOST)
        except requests.RequestException as e:
            log.debug("falha em %s: %s", url, e)
        return None


def candidato(url, titulo, resumo, data_pub, fonte, tipo):
    return {"url": url, "titulo": (titulo or "").strip(), "resumo": (resumo or "").strip()[:600],
            "data_pub": data_pub, "fonte": fonte, "tipo": tipo}


# ----------------------------------------------------------------------------- descoberta (fontes)
def _itens_plone(html: str, base: str, padrao_link: str):
    """Extrai (url, título, trecho, data) de listagens/buscas Plone clássicas (PF, Receita)."""
    soup = BeautifulSoup(html, "html.parser")
    vistos = set()
    for a in soup.select("h2 a[href], h3 a[href], a.summary[href], .result-title a[href], .searchResults dt a[href]"):
        url = urljoin(base, a["href"]).split("?")[0]
        if not re.search(padrao_link, url) or url in vistos:
            continue
        vistos.add(url)
        trecho, alvo = [], a.find_parent(["h2", "h3", "dt", "li"]) or a
        for el in alvo.next_elements:
            if getattr(el, "name", None) in ("h2", "h3", "dt") and el is not alvo:
                break
            if isinstance(el, str):
                trecho.append(el.strip())
            if sum(map(len, trecho)) > 700:
                break
        txt = " ".join(t for t in trecho if t)
        m = re.search(r"publicado\s+(\d{2}/\d{2}/\d{4})", txt, re.I)
        yield url, a.get_text(" ", strip=True), txt, (para_data(m.group(1)) if m else data_da_url(url))


def fonte_pf(http: Http, desde: date):
    """Listagem paginada da PF (cobre ~3 meses) + busca interna por termo (alcança meses anteriores)."""
    base, padrao = "https://www.gov.br/pf/pt-br/assuntos/noticias", r"/noticias/20\d{2}/\d{2}/"
    for inicio in range(0, 60 * 40, 60):
        r = http.get(f"{base}?b_start:int={inicio}")
        if not r:
            break
        itens = list(_itens_plone(r.text, base, padrao))
        if not itens:
            break
        for url, tit, txt, dt in itens:
            yield candidato(url, tit, txt, dt, "gov.br/pf", "Oficial")
        datas = [d for *_, d in itens if d]
        if datas and min(datas) < desde:
            break
    yield from _busca_plone(http, "https://www.gov.br/pf", padrao, desde, "gov.br/pf")


def fonte_receita(http: Http, desde: date):
    yield from _busca_plone(http, "https://www.gov.br/receitafederal",
                            r"/noticias/20\d{2}/", desde, "gov.br/receitafederal")


def _busca_plone(http: Http, site: str, padrao: str, desde: date, nome: str, tipo: str = "Oficial"):
    for termo in TERMOS_BUSCA:
        for inicio in range(0, 200, 20):
            url = (f"{site}/@@search?SearchableText={quote_plus(termo)}"
                   f"&sort_on=Date&sort_order=reverse&b_start:int={inicio}")
            r = http.get(url)
            if not r:
                break
            itens = list(_itens_plone(r.text, site, padrao))
            if not itens:
                break
            for u, tit, txt, dt in itens:
                if dt is None or dt >= desde - timedelta(days=31):
                    yield candidato(u, tit, txt, dt, nome, tipo)
            datas = [d for *_, d in itens if d]
            if datas and max(datas) < desde:
                break


def fonte_prf(http: Http, desde: date):
    """PRF (Plone 6/Volto): a página monta a lista por JavaScript; usamos a API REST que a alimenta."""
    api = "https://www.gov.br/prf/++api++/pt-br/noticias/@search"
    obteve = False
    for termo in TERMOS_BUSCA:
        url = (f"{api}?SearchableText={quote_plus(termo)}&sort_on=effective&sort_order=reverse"
               f"&b_size=50&metadata_fields=effective&metadata_fields=description")
        for _ in range(6):
            r = http.get(url, headers={"Accept": "application/json"})
            if not r:
                break
            try:
                js = r.json()
            except ValueError:
                break
            obteve = True
            itens = js.get("items", [])
            for it in itens:
                u = it.get("@id", "").replace("/++api++", "")
                dt = para_data(it.get("effective"))
                if dt and dt >= desde:
                    yield candidato(u, it.get("title"), it.get("description"), dt, "gov.br/prf", "Oficial")
            datas = [para_data(i.get("effective")) for i in itens]
            datas = [d for d in datas if d]
            nxt = (js.get("batching") or {}).get("next")
            if not nxt or not datas or min(datas) < desde:
                break
            url = nxt
    if not obteve:
        log.warning("PRF: API REST indisponível; tentando navegador (Playwright).")
        yield from _prf_playwright(desde)


def _prf_playwright(desde: date):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log.warning("PRF: instale 'playwright' (pip install playwright && playwright install chromium) "
                    "para usar o plano B. A PRF seguirá coberta pela imprensa.")
        return
    with sync_playwright() as p:
        nav = p.chromium.launch()
        pg = nav.new_page(user_agent=UA)
        pg.goto("https://www.gov.br/prf/pt-br/noticias", wait_until="networkidle", timeout=60000)
        html = pg.content()
        nav.close()
    for url, tit, txt, dt in _itens_plone(html, "https://www.gov.br/prf/pt-br/", r"/noticias/"):
        if not dt or dt >= desde:
            yield candidato(url, tit, txt, dt, "gov.br/prf", "Oficial")


def fonte_sindireceita(http: Http, desde: date):
    url = "https://sindireceita.org.br/noticias/categorias/aduana"
    for _ in range(40):
        r = http.get(url)
        if not r:
            break
        soup = BeautifulSoup(r.text, "html.parser")
        datas = []
        for a in soup.find_all("a", href=re.compile(r"/noticias/20\d{2}/\d{2}/\d{2}/")):
            u = urljoin(url, a["href"])
            dt = data_da_url(u)
            datas.append(dt)
            tit = a.get_text(" ", strip=True)
            if tit and dt and dt >= desde:
                yield candidato(u, tit, "", dt, "sindireceita.org.br", "Imprensa")
        prox = soup.find("a", rel="next") or soup.find("a", string=re.compile(r"Pr[óo]xim|›|»"))
        if not prox or not datas or min(d for d in datas if d) < desde:
            break
        url = urljoin(url, prox["href"])


def fonte_imprensa(http: Http, desde: date):
    """Google Notícias (RSS): cobre portais nacionais e locais com uma consulta por janela de tempo."""
    orgaos = '(PRF OR "Polícia Federal" OR "Receita Federal" OR FICCO)'
    hoje = DATA_FIM or date.today()
    janelas, ini = [], desde
    while ini <= hoje:                       # janelas mensais: o RSS devolve no máx. ~100 itens
        fim = min(date(ini.year + (ini.month == 12), ini.month % 12 + 1, 1), hoje + timedelta(days=1))
        janelas.append((ini, fim))
        ini = fim
    for termo in TERMOS_BUSCA:
        for a, b in janelas:
            q = f'"{termo}" {orgaos} after:{a.isoformat()} before:{b.isoformat()}'
            r = http.get(f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=pt-BR&gl=BR&ceid=BR:pt-419")
            if not r:
                continue
            try:
                raiz = ET.fromstring(r.content)
            except ET.ParseError:
                continue
            for it in raiz.iter("item"):
                tit = it.findtext("title") or ""
                src = it.find("source")
                yield candidato(it.findtext("link"), re.sub(r"\s+-\s+[^-]+$", "", tit),
                                BeautifulSoup(it.findtext("description") or "", "html.parser").get_text(" "),
                                para_data(it.findtext("pubDate")),
                                (src.get("url") if src is not None else "") or "news.google.com", "Imprensa")


def fonte_mj(http: Http, desde: date):
    """Ministério da Justiça (gov.br/mj): notas das FICCOs e de operações integradas."""
    yield from _busca_plone(http, "https://www.gov.br/mj", r"/assuntos/noticias/", desde, "gov.br/mj", tipo="Oficial-outro")


# Sites oficiais e institucionais consultados pelo Google Notícias com o operador site:
SITES_OFICIAIS = {
    "agenciagov.ebc.com.br": "Oficial-outro",       # Agência Gov (EBC): reproduz notas de PF, PRF e Receita
    "agenciabrasil.ebc.com.br": "Imprensa",
    "ssp.ba.gov.br": "Oficial-outro", "ssp.sp.gov.br": "Oficial-outro", "sesp.mt.gov.br": "Oficial-outro",
    "sejusp.ms.gov.br": "Oficial-outro", "segurancapublica.rs.gov.br": "Oficial-outro", "sesp.pr.gov.br": "Oficial-outro",
    "ssp.se.gov.br": "Oficial-outro", "sds.pe.gov.br": "Oficial-outro", "sesed.rn.gov.br": "Oficial-outro",
    "sindifisconacional.org.br": "Imprensa", "fenaprf.org.br": "Imprensa", "fenapef.org.br": "Imprensa",
    # por último: gov.br (cobre PF, PRF, Receita e MJ quando os sites recusam o acesso direto).
    # Só www.gov.br/pf|prf|receitafederal|mj conta como "Oficial" — ver tipo_gov(); estaduais (pm.ce.gov.br etc.) não.
    "gov.br": "Oficial",
}
RE_GOV_FEDERAL = re.compile(r"^https?://(?:www\.)?gov\.br/(?:pf|prf|receitafederal|mj)/", re.I)


def tipo_gov(url: str, dom: str, tipo: str) -> str:
    """Rebaixa para "Oficial-outro" qualquer *.gov.br que não seja PF, PRF, Receita ou MJ."""
    d = (dom or "").lower().replace("www.", "")
    if d.endswith(".gov.br"):
        return "Oficial-outro" if tipo == "Oficial" else tipo
    if "gov.br" in (url or "") and "news.google.com" not in url and not RE_GOV_FEDERAL.search(url):
        return "Oficial-outro" if tipo == "Oficial" else tipo
    return tipo


def fonte_sites(http: Http, desde: date):
    """Agência Gov, secretarias estaduais de segurança e sindicatos (só casos com órgão federal citado)."""
    fim = DATA_FIM or date.today()
    grupos = [list(SITES_OFICIAIS)[i:i + 5] for i in range(0, len(SITES_OFICIAIS), 5)]
    for termo in TERMOS_BUSCA:
        for g in grupos:
            sites = " OR ".join(f"site:{d}" for d in g)
            for it in _gn_busca(http, f'"{termo}" ({sites})', desde, fim + timedelta(days=1)):
                dom = it["fonte"] or ""
                tipo = tipo_gov("", dom, next((t for d, t in SITES_OFICIAIS.items() if d in dom), "Imprensa"))
                yield candidato(it["link"], it["titulo"], "", it.get("data"), dom or "news.google.com", tipo)


def fonte_gdelt(http: Http, desde: date):
    """GDELT (banco aberto de notícias, projeto acadêmico): 2º buscador de imprensa, além do Google Notícias."""
    orgaos = '(PRF OR "Polícia Federal" OR "Receita Federal" OR FICCO)'
    fim = DATA_FIM or date.today()
    ini = desde
    while ini <= fim:
        prox = min(ini + timedelta(days=31), fim + timedelta(days=1))
        for termo in TERMOS_BUSCA:
            if len(termo) < 4:                       # GDELT recusa palavras muito curtas fora de frases
                termo = f"{termo} droga"
            url = ("https://api.gdeltproject.org/api/v2/doc/doc?mode=artlist&format=json&maxrecords=250"
                   "&sourcelang=portuguese&sourcecountry=BR"
                   f"&startdatetime={ini:%Y%m%d}000000&enddatetime={prox:%Y%m%d}000000"
                   f"&query={quote_plus(chr(34) + termo + chr(34) + ' ' + orgaos)}")
            r = http.get(url, timeout=40)
            if not r:
                continue
            try:
                arts = r.json().get("articles", [])
            except ValueError:
                continue
            for a in arts:
                sd = a.get("seendate") or ""          # formato 20260115T120000Z
                dt = para_data(f"{sd[:4]}-{sd[4:6]}-{sd[6:8]}") if len(sd) >= 8 else None
                yield candidato(a.get("url"), a.get("title"), "", dt,
                                (a.get("domain") or "").replace("www.", "") or "gdelt", "Imprensa")
        ini = prox


FONTES = {"pf": fonte_pf, "prf": fonte_prf, "receita": fonte_receita, "mj": fonte_mj,
          "sindireceita": fonte_sindireceita, "sites": fonte_sites, "imprensa": fonte_imprensa, "gdelt": fonte_gdelt,
          "labs": lambda http, desde: fonte_labs(http, desde)}
FONTES_FEDERAIS = {"gov.br/pf", "gov.br/prf", "gov.br/receitafederal"}   # dispensam o órgão citado no título


# ----------------------------------------------------------------------------- leitura da notícia
def ler_noticia(http: Http, c: dict) -> tuple[str, str]:
    """Devolve (url_final, texto). Para links do Google Notícias tenta resolver o endereço real."""
    url = _resolver_gnews(c["url"], http)
    r = http.get(url)
    if not r or "news.google.com" in r.url:
        return url, f"{c['titulo']}. {c['resumo']}"          # sem texto completo: usa título+resumo
    html = r.text
    texto = extrair_texto(html)
    if not c.get("data_pub"):
        m = re.search(r'article:published_time"\s+content="([^"]+)"', html) or \
            re.search(r"Publicado em\s+(\d{2}/\d{2}/\d{4})", html)
        c["data_pub"] = para_data(m.group(1)) if m else data_da_url(r.url)
    return r.url, f"{c['titulo']}\n\n{texto}"[:MAX_TEXTO]


# ----------------------------------------------------------------------------- extração
PROMPT = f"""Você extrai dados de notícias brasileiras sobre apreensões. Responda SOMENTE com JSON válido.

Escopo: apreensões com participação de Polícia Federal (inclui FICCO), Polícia Rodoviária Federal ou Receita Federal,
envolvendo: {", ".join(SUBSTANCIAS)}. Ignore outras drogas (maconha, cocaína etc.), mas cite-as em "observacoes".
Não são apreensões: incinerações, balanços/estatísticas, operações sem material apreendido descrito → relevante=false.
Rebite/anfetamina com menos de 100 comprimidos (porte ou pequeno tráfico) fica fora; para LSD, ecstasy, MDA e MDMA
o pequeno tráfico entra.
Uma notícia pode ter várias ocorrências distintas (locais/datas diferentes): uma entrada em "eventos" para cada.

Formato:
{{"relevante": bool, "eventos": [{{
  "data": "AAAA-MM-DD" (data da apreensão; se ausente, a da publicação), "data_aproximada": bool,
  "uf": "SP", "municipio": "Guarulhos",
  "modal": um de {list(MODAIS)},
  "instituicao": a que detectou ou liderou, um de {list(INSTITUICOES)},
  "orgaos_envolvidos": "ex.: Receita Federal + PF",
  "presos": "Sim"|"Não"|"{NI}", "n_presos": int|null, "presos_obs": str|null,
  "arma": "Sim"|"Não"|"{NI}" (munição sem arma = "Não" e descreva em arma_detalhe), "arma_detalhe": str|null,
  "dinheiro": "Sim"|"Não"|"{NI}", "dinheiro_valor": número em reais|null,
  "adolescentes": int|null (adolescentes apreendidos/conduzidos),
  "origem": str|null (de onde a droga veio, se citado: "Rio de Janeiro/RJ", "México"), "origem_uf": "RJ"|null,
  "destino": str|null (para onde ia, se citado), "destino_uf": "CE"|null,
  "itens": [{{"substancia": uma das categorias acima, "descricao": str,
             "qtd_kg": número|null (converta g e t para kg), "qtd_unidades": número|null,
             "unidade": "comprimidos"|"frascos"|"ampolas"|"micropontos"|"selos"|"litros"|...|null}}],
  "observacoes": str (curta: contexto, valores aproximados, dúvidas)
}}]}}
Regras: não invente números; "cerca de/quase/mais de" vira o número citado e "aproximado" em observacoes.
"ice" é ambíguo (pode ser haxixe/"ice hash"): só classifique como Metanfetamina se o texto disser metanfetamina
explicitamente; em todo caso comece "observacoes" com "Conferir: ice".
MD/MD cristal é Ecstasy/MDMA. "Equipe K9"/"cão K9" é a unidade de cães farejadores, não droga; "droga K"/K2/K4/K9 como
substância é Canabinoides sintéticos. Lança-perfume/loló/cloretila (inalantes) estão fora do escopo.
Benzodiazepínicos e tramadol: só quando a apreensão é ilícita (contrabando, falsificação, sem registro, tráfico).
Solventes (acetona/tolueno): só em volume de carga ligado a refino ou contrabando. "Selo" só conta se for droga.
Data: use a data do fato citada no texto ("neste domingo (15)"); se o texto trouxer data incoerente, use a mais
provável e comece "observacoes" com "Conferir data".
"Encaminhado à delegacia" sem menção a prisão → presos="{NI}". Use null quando a notícia não informar."""


class Extrator:
    def __init__(self, usar_llm: bool):
        self.cli = None
        if usar_llm and anthropic and os.getenv("ANTHROPIC_API_KEY"):
            self.cli = anthropic.Anthropic()
        elif usar_llm:
            log.warning("Sem ANTHROPIC_API_KEY ou pacote 'anthropic': usando extração heurística (revisar).")
        self.chamadas = 0

    def __call__(self, texto: str, c: dict) -> dict:
        return self._llm(texto, c) if self.cli else self._heuristica(texto, c)

    def _llm(self, texto, c):
        msg = f"Fonte: {c['fonte']} | publicada em: {c.get('data_pub')}\n\n{texto}"
        for tentativa in range(2):
            try:
                r = self.cli.messages.create(model=MODELO, max_tokens=1800, system=PROMPT,
                                             messages=[{"role": "user", "content": msg}])
                self.chamadas += 1
                bruto = "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
                bruto = re.sub(r"^```(?:json)?|```$", "", bruto.strip(), flags=re.M).strip()
                return json.loads(bruto)
            except json.JSONDecodeError:
                msg += "\n\nATENÇÃO: responda apenas com o JSON, sem texto extra."
            except Exception as e:  # erro de API: não derruba a execução
                log.warning("API falhou (%s): %s", c["url"], e)
                time.sleep(3 * (tentativa + 1))
        return {"relevante": False, "erro": True}

    @staticmethod
    def _heuristica(texto, c):
        """Plano B sem API: captura o essencial e marca para revisão."""
        itens = []
        for cat, (_, rx) in SUBSTANCIAS.items():
            if re.search(rx, texto, re.I):
                kg = un = unidade = None
                m = re.search(r"(\d[\d.]*(?:,\d+)?)\s*(toneladas?|kg|quilos?|gramas?)\b[^.]{0,60}?(?:" + rx + ")",
                              texto, re.I)
                if m:
                    v = float(m.group(1).replace(".", "").replace(",", "."))
                    u = m.group(2).lower()
                    kg = v * 1000 if u.startswith("tonelada") else v / 1000 if u.startswith("grama") else v
                m2 = re.search(r"(\d[\d.]*)\s*(comprimidos|frascos|ampolas|micropontos|selos|cartelas)[^.]{0,40}?(?:"
                               + rx + ")", texto, re.I)
                if m2:
                    un, unidade = float(m2.group(1).replace(".", "")), m2.group(2).lower()
                itens.append({"substancia": cat, "descricao": "extração automática (revisar)",
                              "qtd_kg": kg, "qtd_unidades": un, "unidade": unidade})
        inst = PRF if re.search(r"\bPRF\b|rodovi[áa]ria federal", texto, re.I) else \
            RF if re.search(r"receita federal", texto, re.I) else PF
        loc = re.search(r"\bem ([A-ZÁÉÍÓÚÂÊÔÃÕÇ][\wÀ-ú' ]{2,40})\s*[/(-]\s*([A-Z]{2})\b", texto)
        return {"relevante": bool(itens), "revisar": True, "eventos": [{
            "data": str(c.get("data_pub") or ""), "data_aproximada": True,
            "uf": loc.group(2) if loc else "", "municipio": loc.group(1).strip() if loc else "",
            "modal": "Outro", "instituicao": inst, "orgaos_envolvidos": inst,
            "presos": "Sim" if re.search(r"\bpres[oa]s?\b|pris[ãa]o em flagrante", texto, re.I) else NI,
            "n_presos": None, "arma": NI, "dinheiro": NI, "itens": itens,
            "observacoes": "Extraído sem IA: conferir campos."}]} if itens else {"relevante": False}


# ----------------------------------------------------------------------------- normalização (formato do painel)
def _num(v):
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def fmt_num(v: float, casas=3) -> str:
    s = f"{v:,.{casas}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return s.rstrip("0").rstrip(",") if "," in s else s


# termos padronizados do painel
UNIDADES_PADRAO = {"comprimido": "comprimidos", "comprimidos": "comprimidos", "cartela": "cartelas", "frasco": "frascos",
                   "ampola": "ampolas", "microponto": "micropontos", "selo": "selos", "unidade": "unidades", "porção": "porções",
                   "porcao": "porções", "papelote": "papelotes", "invólucro": "invólucros", "recipiente": "recipientes",
                   "pacote": "pacotes", "litro": "litros", "pino": "pinos"}
PAISES = ["Bolívia", "Paraguai", "Uruguai", "Argentina", "Peru", "Colômbia", "Venezuela", "Chile", "México", "Panamá", "Estados Unidos",
          "Portugal", "Espanha", "Holanda", "Países Baixos", "Bélgica", "Alemanha", "França", "Itália", "Reino Unido", "China", "Índia",
          "África do Sul", "Canadá"]


def padroniza_unidade(u: str | None) -> str | None:
    if not u:
        return u
    base = re.sub(r"\s*\(.*\)$", "", str(u).strip().lower())
    return UNIDADES_PADRAO.get(base, UNIDADES_PADRAO.get(base.rstrip("s"), base))


def pais_de(txt: str | None) -> str:
    if not txt:
        return ""
    return next((p for p in PAISES if p.lower() in txt.lower()), "Brasil" if re.search(r"/[A-Z]{2}\b", txt) else "")


def rota_do_texto(texto: str) -> tuple[str, str]:
    """Origem e destino citados no texto (sugestão para conferência)."""
    t = texto or ""
    o = re.search(r"(?:vind[oa]s? d[eoa]s?|enviad[oa]s? d[eoa]s?|procedente d[eoa]s?|despachad[oa]s? em|sa[íi]u d[eoa]s?|voo (?:vindo )?d[eoa]s?|origem:?)\s+([A-ZÁÉÍÓÚÂÊÔÃÕ][\wÀ-ú.' -]{2,40}?)(?=[,.;)]|\s+(?:com|para|rumo|e |onde)|$)", t)
    dst = re.search(r"(?:com destino (?:a|à|ao|para)|destinad[oa]s? (?:a|à|ao|para)|rumo (?:a|à|ao)|que seguia para|seguiam? para|levaria para|destino:?)\s+([A-ZÁÉÍÓÚÂÊÔÃÕ][\wÀ-ú.' -]{2,40}?)(?=[,.;)]|\s+(?:com|onde|e )|$)", t)
    return (o.group(1).strip() if o else "", dst.group(1).strip() if dst else "")


def linha_painel(ev: dict, item: dict, evento_id: int, seq: int, c: dict, url: str) -> dict | None:
    sub = item.get("substancia")
    if sub not in SUBSTANCIAS or ev.get("instituicao") not in INSTITUICOES:
        return None
    dt = para_data(ev.get("data")) or c.get("data_pub")
    if not dt or dt < DATA_MINIMA:
        return None
    classe = SUBSTANCIAS[sub][0]
    kg, un = _num(item.get("qtd_kg")), _num(item.get("qtd_unidades"))
    if sub == "Anfetamina (rebite)" and (un is None or un < MIN_REBITE) and not kg:
        return None                                   # rebite: só 100 comprimidos ou mais
    unidade = padroniza_unidade(item.get("unidade") or "unidades") if un is not None else None
    if classe == "Precursor químico" and kg and kg >= 1000:
        qtd = f"≈ {fmt_num(kg / 1000, 1)} t"
    elif kg is not None and un is not None and sub == "Ecstasy/MDMA" and str(unidade).startswith("comprimido"):
        qtd = f"{fmt_num(un, 0)} {unidade} ({fmt_num(kg)} kg)"   # regra do painel: ecstasy conta pelos comprimidos
    elif kg is not None and un is not None:
        qtd = f"{fmt_num(kg)} kg ({fmt_num(un, 0)} {unidade})"
    elif kg is not None:
        qtd = f"{fmt_num(kg)} kg"
    elif un is not None:
        qtd = f"{fmt_num(un, 0)} {unidade}"
    else:
        qtd = "Não informada"
    presos, n = ev.get("presos") or NI, ev.get("n_presos")
    adol = ev.get("adolescentes") or 0
    presos_qtd = (str(n) if n is not None else "0" if presos == "Não" else NI) + \
        (f" (+{adol} adolescente{'s' if adol > 1 else ''})" if adol else "")       # formato padronizado: "N" ou "N (+A adolescentes)"
    arma, adet = ev.get("arma") or NI, ev.get("arma_detalhe")
    din, dval = ev.get("dinheiro") or NI, _num(ev.get("dinheiro_valor"))
    mun, uf = (ev.get("municipio") or "").strip(), (ev.get("uf") or "").strip().upper()
    mun, cod_ibge = municipio_oficial(mun, uf)
    obs = (ev.get("observacoes") or "").strip()
    if ev.get("presos_obs") and ev["presos_obs"].lower() not in obs.lower():
        obs = f"{obs} {ev['presos_obs']}.".strip()
    if arma == "Não" and adet and adet.lower() not in obs.lower():
        obs = f"{obs} {adet}.".strip()
    if ev.get("data_aproximada"):
        obs = ("Data aproximada. " + obs).strip()
    eid = f"BR{dt:%y}-{evento_id:03d}"
    return {
        "id": f"{eid}-{seq}", "evento_id": eid, "data": dt.isoformat(), "data_br": f"{dt:%d/%m/%Y}",
        "ano": dt.year, "mes": dt.month, "instituicao": ev["instituicao"],
        "orgaos_envolvidos": ev.get("orgaos_envolvidos") or ev["instituicao"],
        "uf": uf, "municipio": mun, "local": f"{mun}/{uf}" if mun else uf,
        "modal": ev.get("modal") if ev.get("modal") in MODAIS else "Outro",
        "substancia": sub, "classe": classe, "sintetica": "Sim", "descricao": item.get("descricao") or "",
        "qtd_kg": kg, "qtd_unidades": un, "unidade": unidade, "quantidade": qtd,
        "presos": presos, "n_presos": n, "presos_qtd": presos_qtd,
        "arma": arma, "arma_detalhe": adet,
        "armas": (adet or "Arma de fogo") if arma == "Sim" else arma,
        "dinheiro": din, "dinheiro_valor": dval,
        "dinheiro_txt": f"R$ {fmt_num(dval, 0)}" if dval else "Valor não informado" if din == "Sim" else din,
        "tipo_fonte": "Oficial" if c["tipo"].startswith("Oficial") else "Imprensa", "fonte_nome": c["fonte"] if "gov.br" in url else (urlparse(url).netloc.replace("www.", "") or c["fonte"]),
        "fonte_url": url, "fontes_secundarias": [], "fontes_extra": [], "observacoes": obs[:400],
        "revisar": bool(c.get("revisar")), "data_coleta": date.today().isoformat(), "cod_ibge": cod_ibge,
        "origem": ev.get("origem") or "", "origem_uf": (ev.get("origem_uf") or "").upper(), "origem_pais": pais_de(ev.get("origem")),
        "destino": ev.get("destino") or "", "destino_uf": (ev.get("destino_uf") or "").upper(), "destino_pais": pais_de(ev.get("destino")),
    } | {"confianca": None}


# ----------------------------------------------------------------------------- confiança e municípios (IBGE)
def confianca(r: dict) -> str:
    """Alta: nota oficial ou 2+ fontes. Média: 1 fonte de imprensa lida. Baixa: marcada para conferência
    (só título, "ice", data incoerente) ou link do Google Notícias não resolvido."""
    obs = (r.get("observacoes") or "").lstrip()
    if obs.startswith("Conferir") or r.get("revisar") or "news.google.com" in (r.get("fonte_url") or ""):
        return "Baixa"
    urls = {r.get("fonte_url")} | {f["url"] if isinstance(f, dict) else f
                                   for f in (r.get("fontes_extra") or []) + (r.get("fontes_secundarias") or [])}
    urls.discard(None)
    return "Alta" if r.get("tipo_fonte") == "Oficial" or len(urls) >= 2 else "Média"


_IBGE: dict | None = None
ALIAS_MUN = {("assu", "RN"): "acu", ("brasilia", "DF"): "brasilia"}   # grafias populares x nome oficial


def tabela_ibge(http: "Http | None" = None) -> dict:
    """{(nome_sem_acento, UF): (nome_oficial, código)} a partir da API de localidades do IBGE (com cache local)."""
    global _IBGE
    if _IBGE is not None:
        return _IBGE
    dados = None
    if ARQ_IBGE.exists():
        dados = json.loads(ARQ_IBGE.read_text("utf-8"))
    else:
        r = (http or Http()).get(URL_IBGE, timeout=60)
        if r:
            try:
                dados = [{"id": m["municipio-id"], "nome": m["municipio-nome"], "uf": m["UF-sigla"]} for m in r.json()]
                ARQ_IBGE.parent.mkdir(parents=True, exist_ok=True)
                ARQ_IBGE.write_text(json.dumps(dados, ensure_ascii=False), "utf-8")
            except (ValueError, KeyError) as e:
                log.warning("IBGE: resposta inesperada (%s)", e)
    _IBGE = {(sem_acento(m["nome"]), m["uf"]): (m["nome"], m["id"]) for m in (dados or [])}
    if not _IBGE:
        log.warning("IBGE: tabela de municípios indisponível; nomes ficam como vieram.")
    return _IBGE


def municipio_oficial(nome: str, uf: str) -> tuple[str, int | None]:
    """Nome oficial do IBGE e código; aceita grafia sem acento ou pequena variação (ex.: Corumba, Assu)."""
    tab = tabela_ibge()
    if not tab or not nome or not uf:
        return nome, None
    chave = (sem_acento(nome), uf.upper())
    for k in (chave, (ALIAS_MUN.get(chave, chave[0]), chave[1])):
        if k in tab:
            return tab[k]
    nomes_uf = [n for (n, u) in tab if u == uf.upper()]
    perto = difflib.get_close_matches(chave[0], nomes_uf, n=1, cutoff=0.85)
    return tab[(perto[0], uf.upper())] if perto else (nome, None)


def padronizar_municipios():
    """Gera dados/municipios_mapa.json: nome na base -> nome oficial e código IBGE (a base não é reescrita)."""
    base, _ = carregar()
    tabela_ibge(Http())
    mapa = {}
    for r in base + carregar_labs():          # apreensões e laboratórios
        k = f"{r.get('municipio')}/{r.get('uf')}"
        if k in mapa:
            continue
        nome, cod = municipio_oficial(r.get("municipio", ""), r.get("uf", ""))
        mapa[k] = {"nome_oficial": nome, "cod_ibge": cod, "alterado": nome != r.get("municipio"), "encontrado": cod is not None}
    ARQ_MAPA_MUN.write_text(json.dumps(mapa, ensure_ascii=False, indent=1), "utf-8")
    alt = [k for k, v in mapa.items() if v["alterado"]]
    nao = [k for k, v in mapa.items() if not v["encontrado"]]
    log.info("Municípios: %d na base; %d com grafia corrigida; %d não encontrados no IBGE: %s",
             len(mapa), len(alt), len(nao), ", ".join(nao) or "—")


# ----------------------------------------------------------------------------- laboratórios clandestinos
# Tipos segundo UNODC, "Guidelines for the Dismantling of Clandestine Laboratories" (2024), cap. 3 e 4,
# mais as categorias do projeto (refino de cocaína, inalantes, descarte de resíduos, equipamento apreendido).
# Para laboratórios vale qualquer força policial ou órgão de justiça (federal, estadual ou municipal).
LAB_TERMOS = ["laboratório clandestino", "laboratório de drogas", "laboratório de drogas sintéticas",
              "laboratório de ecstasy", "laboratório de metanfetamina", "laboratório de droga K",
              "laboratório de cocaína", "refino de cocaína", "refinaria de cocaína", "laboratório de crack",
              "laboratório de lança-perfume", "fábrica de lança-perfume", "fábrica de loló",
              "prensa de comprimidos", "máquina de fazer comprimidos", "fábrica de comprimidos",
              "laboratório de drogas desmontado", "descarte de resíduos químicos drogas"]
RE_LAB = re.compile(
    r"laborat[óo]rios?|refinarias?|refino de (?:coca|pasta)|f[áa]bricas? (?:de|clandestina)[^.]{0,30}?(?:comprimid|lan[çc]a|lol[óo]|drogas?|coca|crack|cloreto)"
    r"|cozinha d[ae] (?:droga|crack|coca)|prensas? (?:de|para|hidr[áa]ulica)[^.]{0,20}(?:comprimid|pastilh|droga|coca|maconha)"
    r"|m[áa]quinas? (?:de |para )?(?:fazer |prensar |produzir )?comprimidos|pastilhadeiras?|encapsuladoras?"
    r"|pun[çc][õo]es|descarte (?:irregular )?de (?:res[íi]duos|produtos) qu[íi]micos", re.I)
RE_LAB_NAO = re.compile(
    r"laborat[óo]rios? (?:de an[áa]lises|cl[íi]nic|de inform[áa]tica|de per[íi]cia|de qu[íi]mica forense|de criminal[íi]stica"
    r"|de tecnologia contra|de lavagem|farmac[êe]utic|de ensino|escolar|maker|de ideias|de inova)|laudo|instituto de criminal"
    r"|laborat[óo]rio (?:central|oficial|da pol[íi]cia|da pf|do inc)", re.I)
RE_LAB_DROGA = re.compile(r"drogas?|entorpecente|narc[óo]tic|coca[íi]na|crack|pasta[- ]base|maconha|haxixe|lan[çc]a[- ]perfume|lol[óo]"
                          r"|cloreto de etila|ecstasy|mdma|metanfetamina|anfetamina|\blsd\b|sint[ée]tic|comprimidos? (?:de|com) droga", re.I)
RE_POLICIA = re.compile(r"pol[íi]cia|policiais|(?-i:\b(?:PM|PC|PF|PRF|MP|GCM|BPM)\b)|receita federal|ficco|denarc|draco|gaeco|deic|denar"
                        r"|minist[ée]rio p[úu]blico|justi[çc]a|guarda municipal|bope|for[çc]a t[áa]tica|rotam|batalh[ãa]o|delegacia|delegado"
                        r"|ex[ée]rcito|gefron|dof\b|garras|choque", re.I)
RE_LAB_ACAO = re.compile(r"desmont|desarticul|estour|fech|interdit|descobr|localiz|encontr|flagr|apreend|apreens|prend|pris|deflagr|fecha", re.I)

TIPOS_LAB = [   # ordem = prioridade quando só um tipo aparece
    ("Descarte de resíduos", r"descart|despej|res[íi]duos? (?:qu[íi]mic|t[óo]xic)|lixo qu[íi]mico|tambores abandonados"),
    ("Inalantes", r"lan[çc]a[- ]perfume|lol[óo]|cloreto de etila|cloretila|inalante"),
    ("Refino de cocaína", r"refin(?:o|aria|ar)|pasta[- ]base|cloridrato de coca|(?:laborat[óo]rio|cozinha|f[áa]brica) de (?:coca|crack)|preparo de crack"),
    ("Comprimidos", r"prensas?|pastilhadeira|encapsul|pun[çc][õo]es|matrizes? com logo|m[áa]quinas? (?:de |para )?(?:fazer |prensar )?comprimidos|comprimidos? (?:eram|sendo) (?:fabricad|produzid|prensad)"),
    ("Precursores", r"(?:produ|fabric|sintetiz|extra)\w*[^.]{0,50}(?:precursor|\bp-?2-?p\b|\bbmk\b|\bpmk\b|mdp-?2-?p|efedrina|pseudoefedrina|nitropropeno|safrol)"),
    ("Síntese", r"reatore?s?|bal[õo]es? (?:de|volum)|condensador|manta aquecedora|s[íi]ntese|sintetiz|evaporador rotativo"
                r"|produ[çz][ãa]o de (?:metanfetamina|ecstasy|mdma|drogas? sint|ketamina|cetamina|droga k|fentanil)"),
    ("Processamento, corte e embalagem", r"mistur|dilu[íi]|batiz|\bcorte\b|cafe[íi]na|lidoca[íi]na|manitol|fracion|embal|seladora|balan[çc]as? de precis"),
]
NUCLEO_LAB = {"Síntese", "Precursores", "Comprimidos"}
EQUIP_LAB = {"prensa": r"prensas?", "punções/matrizes": r"pun[çc][õo]es|matrizes?", "encapsuladora": r"encapsuladora",
             "máquina de comprimidos": r"m[áa]quinas? (?:de |para )?(?:fazer |prensar )?comprimidos|pastilhadeira",
             "reator": r"reatore?s?", "vidraria (balões, condensador)": r"bal[õo]es|condensador|vidraria|b[ée]queres?|kitassato",
             "manta aquecedora": r"manta aquecedora", "evaporador rotativo": r"evaporador rotativo|rotaevaporador",
             "estufa/secadora": r"estufas?|secadora", "micro-ondas": r"micro-?ondas", "liquidificador": r"liquidificador",
             "balança de precisão": r"balan[çc]as?(?: de precis[ãa]o)?", "seladora": r"seladora",
             "tambores/bombonas": r"tambores?|bombonas?", "cilindros de gás": r"cilindros?", "máscaras/EPI": r"m[áa]scaras?"}
RISCOS_LAB = {"explosivos": r"explosiv|deton", "armadilhas": r"armadilha", "gás comprimido": r"cilindros?|g[áa]s comprimido|botij",
              "produtos inflamáveis": r"inflam[áa]v|solvent", "resíduos/contaminação": r"res[íi]duo|contamina|t[óo]xic"}
LOCAIS_LAB = [("Remessa", r"correios|encomenda|remessa|transportadora"), ("Embarcação", r"barco|embarca[çc]|lancha"),
              ("Hotel/motel", r"\bhotel|\bmotel|pousada"), ("Imóvel rural", r"s[íi]tio|ch[áa]cara|fazenda|zona rural|[áa]rea rural|assentamento"),
              ("Galpão/indústria", r"galp[ãa]o|ind[úu]stria|empresa|dep[óo]sito"), ("Comércio", r"\bloja|com[ée]rcio|oficina|farm[áa]cia|bar\b"),
              ("Veículo", r"\btrailer|motor-?home|laborat[óo]rio m[óo]vel|dentro (?:de|do) (?:um )?(?:carro|caminh[ãa]o|ve[íi]culo)"),
              ("Residência", r"\bcasa\b|resid[êe]ncia|apartamento|kitnet|quitinete|im[óo]vel|cozinha|quarto")]
RE_ESC_IND = re.compile(r"industrial|super ?laborat|reatores? industri|toneladas?|capacidade (?:de produ[çz][ãa]o )?de [\d.,]+ ?(?:mil )?(?:kg|quilos|toneladas)|maior laborat", re.I)
RE_ESC_MED = re.compile(r"galp[ãa]o|s[íi]tio|ch[áa]cara|fazenda|estrutura (?:completa|profissional)|grande porte|v[áa]rias? (?:etapas|rea[çc]|prensas)", re.I)
RE_ESC_PEQ = re.compile(r"cozinha|resid[êe]ncia|apartamento|kitnet|quitinete|quarto|pequeno|caseir|improvisad", re.I)


def candidata_lab(texto: str) -> bool:
    """Notícia de laboratório, local de descarte ou equipamento de produção de drogas, com ação policial/judicial."""
    if not texto or RE_DESCARTE.search(texto):
        return False
    if not RE_LAB.search(texto) or RE_LAB_NAO.search(texto):
        return False
    equip = re.search(r"prensas? (?:de|para) (?:comprimid|pastilh)|m[áa]quinas? (?:de |para )?(?:fazer |prensar )?comprimidos"
                      r"|pastilhadeira|encapsuladora|pun[çc][õo]es", texto, re.I)          # equipamento de produção já é o indício
    droga = equip or RE_LAB_DROGA.search(texto) or RE_SUBST.search(texto)
    return bool(droga and RE_LAB_ACAO.search(texto) and RE_POLICIA.search(texto))


def classificar_lab(texto: str) -> dict:
    """Sugestão automática de tipo, grupo da droga-alvo, escala, local, equipamentos, riscos, situação e esfera."""
    t = texto or ""
    achados = [n for n, rx in TIPOS_LAB if re.search(rx, t, re.I)]
    nucleo = [n for n in achados if n in NUCLEO_LAB]
    tem_lab = re.search(r"laborat[óo]rio|refinaria|f[áa]brica|cozinha", t, re.I)
    if "Descarte de resíduos" in achados and not re.search(r"em funcionamento|produzi|em plena", t, re.I):
        tipo = "Descarte de resíduos"
    elif "Inalantes" in achados and not nucleo:
        tipo = "Inalantes"
    elif "Refino de cocaína" in achados and not nucleo:
        tipo = "Refino de cocaína"
    elif len(nucleo) >= 2 or (nucleo and len([a for a in achados if a not in ("Processamento, corte e embalagem", "Descarte de resíduos")]) >= 2):
        tipo = "Misto"
    elif nucleo:
        tipo = nucleo[0]
    elif "Processamento, corte e embalagem" in achados:
        tipo = "Processamento, corte e embalagem"
    else:
        tipo = "Não classificado"
    if not tem_lab and re.search(EQUIP_LAB["prensa"] + "|" + EQUIP_LAB["punções/matrizes"] + "|" + EQUIP_LAB["máquina de comprimidos"], t, re.I):
        tipo = "Equipamento apreendido"
    sint = [k for k, (cl, rx) in SUBSTANCIAS.items() if cl == "Droga sintética" and re.search(rx, t, re.I)]
    grupos = (["Sintética"] if sint else []) + (["Cocaína/crack"] if re.search(r"coca[íi]na|crack|pasta[- ]base", t, re.I) else []) \
        + (["Inalantes"] if re.search(TIPOS_LAB[1][1], t, re.I) else [])
    escala = ("Industrial" if RE_ESC_IND.search(t) else "Médio" if RE_ESC_MED.search(t)
              else "Pequeno" if RE_ESC_PEQ.search(t) else "Não informado")
    local = next((n for n, rx in LOCAIS_LAB if re.search(rx, t, re.I)), "Outro/não informado")
    situacao = ("Em montagem" if re.search(r"em montagem|sendo montad|ainda (?:em|sendo) instal", t, re.I)
                else "Inativo/abandonado" if re.search(r"abandonad|desativad|inativ", t, re.I)
                else "Em funcionamento" if re.search(r"em funcionamento|em plena (?:produ|atividade)|produzindo|em opera[çc][ãa]o|ativo", t, re.I)
                else "Não informado")
    fed, est = bool(RE_ORGAO.search(t)), bool(re.search(r"pol[íi]cia (?:civil|militar)|(?-i:\b(?:PM|PC|BPM)\b)|denarc|draco|deic|bope|for[çc]a t[áa]tica|rotam|batalh|choque|garras|gefron|dof\b", t, re.I))
    jud = bool(re.search(r"minist[ée]rio p[úu]blico|gaeco|(?-i:\bMP\b)|justi[çc]a|judici", t, re.I))
    mun = bool(re.search(r"guarda municipal|(?-i:\bGCM\b)", t, re.I))
    esfera = " + ".join([x for x, ok in (("Federal", fed), ("Estadual", est), ("Municipal", mun), ("Judiciário/MP", jud)) if ok]) or "Não informado"
    return {"tipo_lab": tipo, "tipos_citados": achados, "grupo_droga": grupos or ["Não identificada"], "drogas_alvo": sint,
            "escala": escala, "tipo_local": local, "situacao": situacao, "esfera": esfera,
            "equipamentos": [n for n, rx in EQUIP_LAB.items() if re.search(rx, t, re.I)],
            "riscos": [n for n, rx in RISCOS_LAB.items() if re.search(rx, t, re.I)]}


def carregar_labs() -> list:
    return json.loads(ARQ_LABS.read_text("utf-8")) if ARQ_LABS.exists() else []


def _lab_na_base(texto: str, data_pub, labs: list):
    """Laboratório já registrado: mesmo município citado no texto e data a até 7 dias."""
    dp = para_data(data_pub)
    if not dp:
        return None
    t = sem_acento(texto).lower()
    for r in labs:
        dr = para_data(r.get("data"))
        if dr and abs((dp - dr).days) <= 7 and r.get("municipio") and sem_acento(r["municipio"]).lower() in t:
            return r["id"]
    return None


def fonte_labs(http: Http, desde: date):
    """Laboratórios: Google Notícias e GDELT com os termos de laboratório, sem exigir órgão federal."""
    fim = DATA_FIM or date.today()
    ini = desde
    while ini <= fim:
        prox = min(ini + timedelta(days=31), fim + timedelta(days=1))
        for termo in LAB_TERMOS:
            for it in _gn_busca(http, f'"{termo}"', ini, prox):
                yield candidato(it["link"], it["titulo"], "", it.get("data"), it["fonte"] or "news.google.com", "Imprensa")
            url = ("https://api.gdeltproject.org/api/v2/doc/doc?mode=artlist&format=json&maxrecords=100"
                   "&sourcelang=portuguese&sourcecountry=BR"
                   f"&startdatetime={ini:%Y%m%d}000000&enddatetime={prox:%Y%m%d}000000&query={quote_plus(chr(34) + termo + chr(34))}")
            r = http.get(url, timeout=40)
            try:
                arts = r.json().get("articles", []) if r else []
            except ValueError:
                arts = []
            for a in arts:
                sd = a.get("seendate") or ""
                dt = para_data(f"{sd[:4]}-{sd[4:6]}-{sd[6:8]}") if len(sd) >= 8 else None
                yield candidato(a.get("url"), a.get("title"), "", dt, (a.get("domain") or "").replace("www.", "") or "gdelt", "Imprensa")
        ini = prox


def modo_labs(http, fila_labs, est, seco):
    """Lê as notícias de laboratório, sugere a classificação e acumula em links/laboratorios_pendentes.(json|md)."""
    labs = carregar_labs()
    pend = json.loads(PEND_LABS_JSON.read_text("utf-8")) if PEND_LABS_JSON.exists() else []
    ja = {p["url"] for p in pend} | {p.get("url_original") for p in pend} | set(est.get("urls_labs", []))
    for r in labs:
        ja.add(r.get("fonte_url"))
        ja.update(f["url"] for f in r.get("fontes_extra", []))
    novos = 0
    for c in fila_labs:
        url = _resolver_gnews(c["url"], http)
        if url in ja or c["url"] in ja:
            continue
        ja.update({url, c["url"]})
        txt = ""
        if "news.google.com" not in url:
            r = http.get(url)
            if r:
                txt = extrair_texto(r.text)[:8000]
        texto = f"{c['titulo']} {c['resumo']} {txt}"
        if txt and not candidata_lab(texto):            # o texto completo não confirma laboratório/equipamento
            continue
        m = RE_LAB.search(txt) if txt else None
        fato, alerta_dt = data_do_fato(texto, c.get("data_pub"))
        pend.append({"url": url, "url_original": c["url"], "titulo": c["titulo"], "fonte": c["fonte"], "tipo": c["tipo"],
                     "data_pub": c["data_pub"].isoformat() if c.get("data_pub") else None,
                     "data_fato": fato.isoformat() if fato else "", "alerta_data": alerta_dt or "",
                     "trecho": txt[max(0, m.start() - 300): m.start() + 500] if m else txt[:600],
                     "so_titulo": not txt, "ja_registrado": _lab_na_base(texto, c.get("data_pub"), labs),
                     "substancias": [], **classificar_lab(texto)})
        novos += 1
    est["urls_labs"] = sorted(ja - {None})[-20000:]
    log.info("Laboratórios: %d notícias novas; %d pendentes no total.", novos, len(pend))
    md = _labs_md(pend)
    if seco:
        print(md)
        return
    DIR_LINKS.mkdir(exist_ok=True)
    PEND_LABS_JSON.write_text(json.dumps(pend, ensure_ascii=False, indent=1), "utf-8")
    PEND_LABS_MD.write_text(md, "utf-8")


def _labs_md(pend: list) -> str:
    grupos = agrupar(pend)
    grupos.sort(key=lambda g: max(x["data_pub"] or "" for x in g), reverse=True)
    L = [f"# Laboratórios candidatos — {len(grupos)} casos, {len(pend)} links (atualizado em {datetime.now():%d/%m/%Y %H:%M})", "",
         "Anexe laboratorios_pendentes.json no chat do Claude e peça: “atualize os laboratórios do painel”.", ""]
    for i, g in enumerate(grupos, 1):
        h = g[0]
        dt = para_data(h["data_pub"])
        L.append(f"## {i}. {dt:%d/%m/%Y} · {h['titulo']}" if dt else f"## {i}. s/d · {h['titulo']}")
        L.append(f"LAB · tipo sugerido: **{h['tipo_lab']}** · escala: {h['escala']} · local: {h['tipo_local']} · "
                 f"droga-alvo: {', '.join(h['grupo_droga'])} · esfera: {h['esfera']}")
        if h.get("equipamentos"):
            L.append("Equipamentos citados: " + ", ".join(h["equipamentos"]))
        if h.get("ja_registrado"):
            L.append(f"_Provável caso já registrado: {h['ja_registrado']} (conferir e usar como fonte extra)._")
        for a in sorted({p["alerta_data"] for p in g if p.get("alerta_data")}):
            L.append(f"**⚠️ {a}**")
        if h.get("trecho"):
            L.append(f"> {h['trecho'][:700]}")
        for p in g:
            L.append(f"- [{p['tipo']}{' · só título' if p.get('so_titulo') else ''}] {p['fonte']}: {p['url']}")
        L.append("")
    return "\n".join(L)


# ----------------------------------------------------------------------------- deduplicação
def _qtd_compativel(a: dict, b: dict) -> bool:
    for k in ("qtd_kg", "qtd_unidades"):
        x, y = a.get(k), b.get(k)
        if x is not None and y is not None:
            return abs(x - y) <= 0.2 * max(x, y)
    return True  # uma das versões sem quantidade: decide pelo resto


def mesmo_evento(n: dict, e: dict) -> bool:
    if n["fonte_url"] == e["fonte_url"] and n["substancia"] == e["substancia"]:
        return True
    if n["substancia"] != e["substancia"] or n["uf"] != e["uf"]:
        return False
    if abs((para_data(n["data"]) - para_data(e["data"])).days) > 2:
        return False
    sim = difflib.SequenceMatcher(None, sem_acento(n["municipio"]), sem_acento(e["municipio"])).ratio()
    return sim >= 0.85 and _qtd_compativel(n, e)


def fundir(e: dict, n: dict) -> bool:
    """Funde a versão nova na existente. Oficial prevalece; campos vazios são completados."""
    mudou = False
    if n["tipo_fonte"] == "Oficial" and e["tipo_fonte"] != "Oficial":
        e.setdefault("fontes_secundarias", []).append(e["fonte_url"])
        for k in ("fonte_url", "fonte_nome", "tipo_fonte"):
            e[k] = n[k]
        mudou = True
    elif n["fonte_url"] not in [e["fonte_url"], *e.get("fontes_secundarias", [])]:
        e.setdefault("fontes_secundarias", []).append(n["fonte_url"])
        mudou = True
    for k, ks in (("presos", ("n_presos", "presos_qtd")), ("arma", ("arma_detalhe", "armas")),
                  ("dinheiro", ("dinheiro_valor", "dinheiro_txt"))):
        if e.get(k) in (None, NI) and n.get(k) not in (None, NI):
            e[k] = n[k]
            for kk in ks:
                e[kk] = n[kk]
            mudou = True
    for k in ("qtd_kg", "qtd_unidades"):
        if e.get(k) is None and n.get(k) is not None:
            e[k], e["quantidade"], e["unidade"] = n[k], n["quantidade"], n.get("unidade") or e.get("unidade")
            mudou = True
    nova = confianca(e)                       # mais fontes podem elevar a confiança
    if nova != e.get("confianca"):
        e["confianca"], mudou = nova, True
    return mudou


# ----------------------------------------------------------------------------- persistência
def carregar():
    base = json.loads(ARQ_BASE.read_text("utf-8")) if ARQ_BASE.exists() else []
    if ARQ_ESTADO.exists():
        est = json.loads(ARQ_ESTADO.read_text("utf-8"))
    else:  # primeira execução
        est = {"ultima_execucao": None, "urls_vistas": []}
    urls_base = {r["fonte_url"] for r in base}
    for r in base:  # URLs citadas como fontes secundárias também contam como vistas
        urls_base.update(u for u in r.get("fontes_secundarias", []) if u)
    est["urls_vistas"] = sorted(set(est.get("urls_vistas", [])) | urls_base)
    nums = [int(m.group(1)) for r in base if (m := re.search(r"-(\d+)$", r["evento_id"]))]
    est["ultimo_evento"] = max([est.get("ultimo_evento", 0), *nums, 0])
    return base, est


def gravar(base: list, est: dict, relatorio: str):
    base.sort(key=lambda r: (r["data"], r["id"]))
    ARQ_BASE.parent.mkdir(parents=True, exist_ok=True)
    ARQ_BASE.write_text(json.dumps(base, ensure_ascii=False, indent=1), "utf-8")
    campos = ["id", "data_br", "instituicao", "municipio", "uf", "modal", "classe", "substancia", "quantidade",
              "presos_qtd", "armas", "dinheiro_txt", "tipo_fonte", "fonte_url", "observacoes", "revisar"]
    with ARQ_CSV.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=campos, extrasaction="ignore", delimiter=";")
        w.writeheader()
        w.writerows(base)
    est["urls_vistas"] = est["urls_vistas"][-30000:]
    ARQ_ESTADO.write_text(json.dumps(est, ensure_ascii=False, indent=1), "utf-8")
    DIR_REL.mkdir(exist_ok=True)
    (DIR_REL / f"coleta_{datetime.now():%Y-%m-%d_%H%M}.md").write_text(relatorio, "utf-8")


# ----------------------------------------------------------------------------- execução
def _periodo(args, est) -> date:
    if args.desde:
        desde = para_data(args.desde)
    elif est.get("ultima_execucao"):
        desde = para_data(est["ultima_execucao"]) - timedelta(days=FOLGA_DIAS)
    else:
        desde = DATA_MINIMA
    return max(desde, DATA_MINIMA)


def descobrir(http: Http, fontes: str, desde: date, vistas: set, cont: dict) -> list:
    """Roda as fontes e devolve só as candidatas inéditas (oficiais primeiro)."""
    fila, na_fila, na_lab = [], set(), set()
    for nome in fontes.split(","):
        fn = FONTES.get(nome.strip())
        if not fn:
            continue
        n0 = len(fila)
        try:
            for c in fn(http, desde):
                cont["descobertas"] += 1
                if not c["url"] or c["url"] in vistas or c["url"] in na_fila:
                    continue
                if c.get("data_pub") and c["data_pub"] < desde - timedelta(days=31):
                    continue
                if DATA_FIM and c.get("data_pub") and c["data_pub"] > DATA_FIM + timedelta(days=3):
                    continue
                txt_c = f"{c['titulo']} {c['resumo']}"
                if c["url"] not in na_lab and candidata_lab(txt_c):      # laboratórios: espaço à parte, qualquer força policial
                    na_lab.add(c["url"])
                    cont.setdefault("fila_labs", []).append(dict(c))
                if nome.strip() == "labs":
                    continue
                exige = c["fonte"] not in FONTES_FEDERAIS          # fora dos sites de PF/PRF/Receita, o órgão precisa aparecer
                if candidata(txt_c, exige_orgao=exige):
                    na_fila.add(c["url"])
                    fila.append(c)
                elif cont.get("genericas", 0) < MAX_GENERICAS and candidata_generica(txt_c, exige_orgao=exige):
                    cont["genericas"] = cont.get("genericas", 0) + 1
                    c["ler_corpo"] = True          # só fica se o texto completo citar substância monitorada
                    na_fila.add(c["url"])
                    fila.append(c)
                elif cont.get("sem_orgao", 0) < MAX_SEM_ORGAO and candidata_corpo(txt_c, exige_orgao=exige):
                    cont["sem_orgao"] = cont.get("sem_orgao", 0) + 1
                    c["ler_corpo"] = True          # substância monitorada no texto completo...
                    c["orgao_no_corpo"] = exige    # ...e, fora dos sites federais, PF/PRF/Receita/FICCO no texto
                    na_fila.add(c["url"])
                    fila.append(c)
        except Exception as e:  # uma fonte com problema não derruba as demais
            log.warning("%s: interrompida (%s)", nome, e)
        log.info("%-12s %d candidatas · %d laboratórios até aqui", nome, len(fila) - n0, len(cont.get("fila_labs", [])))
    cont["candidatas"] = len(fila)
    fila.sort(key=lambda c: {"Oficial": 0, "Oficial-outro": 1}.get(c["tipo"], 2))
    return fila


def executar(args):
    base, est = carregar()
    vistas = set(est["urls_vistas"])
    desde = _periodo(args, est)
    log.info("Coletando desde %s", desde)
    http = Http()
    cont = {"descobertas": 0, "candidatas": 0, "lidas": 0, "novas": 0, "fundidas": 0, "irrelevantes": 0}
    fila = descobrir(http, args.fontes, desde, vistas, cont)
    if "labs" in args.fontes.split(","):
        modo_labs(http, cont.get("fila_labs", []), est, args.seco)   # grava junto com o estado no fim
    if args.so_links:
        return modo_links(http, fila, est, desde, cont, args.seco, base)

    extrair = Extrator(not args.sem_llm)
    novas, fundidas, revisar = [], [], []
    for c in fila[: args.max]:
        url, texto = ler_noticia(http, c)
        cont["lidas"] += 1
        repetida = url != c["url"] and url in vistas      # mesmo artigo achado por outro caminho
        vistas.update({c["url"], url})
        if repetida:
            continue
        if c.get("ler_corpo") and not RE_SUBST.search(texto):   # título genérico sem substância monitorada no texto
            cont["irrelevantes"] += 1
            continue
        if c.get("orgao_no_corpo") and not RE_ORGAO.search(texto):   # sem participação federal citada no texto
            cont["irrelevantes"] += 1
            continue
        res = extrair(texto, c)
        c["revisar"] = res.get("revisar", False)
        if RE_ICE.search(texto):                        # "ice": conferência manual obrigatória
            c["revisar"] = True
            for ev in res.get("eventos", []):
                if not (ev.get("observacoes") or "").startswith("Conferir"):
                    ev["observacoes"] = f"{AVISO_ICE} {ev.get('observacoes') or ''}".strip()
        if not res.get("relevante"):
            cont["irrelevantes"] += 1
            continue
        fato, alerta_dt = data_do_fato(texto, c.get("data_pub"))
        for ev in res.get("eventos", []):
            d_ev, dp = para_data(ev.get("data")), para_data(c.get("data_pub"))
            if not alerta_dt and d_ev and dp and ((dp - d_ev).days > 7 or (d_ev - dp).days > 1):
                alerta_dt = f"Conferir data: extraída {d_ev:%d/%m/%Y}, publicação {dp:%d/%m/%Y}."
            if alerta_dt:
                c["revisar"] = True
                ev["observacoes"] = f"{alerta_dt} {ev.get('observacoes') or ''}".strip()
        for ev in res.get("eventos", []):
            est["ultimo_evento"] += 1
            linhas = [l for i, it in enumerate(ev.get("itens", []), 1)
                      if (l := linha_painel(ev, it, est["ultimo_evento"], i, c, url))]
            for l in linhas:
                l["confianca"] = confianca(l)
            alvo_novo = False
            for l in linhas:
                existente = next((e for e in base if mesmo_evento(l, e)), None)
                if existente:
                    if fundir(existente, l):
                        fundidas.append(existente)
                        cont["fundidas"] += 1
                else:
                    base.append(l)
                    novas.append(l)
                    alvo_novo = True
                    if l["revisar"]:
                        revisar.append(l)
            if not alvo_novo:
                est["ultimo_evento"] -= 1   # evento já existia (ou vazio): não consome número
    cont["novas"] = len(novas)

    est["urls_vistas"] = sorted(vistas)
    est["ultima_execucao"] = date.today().isoformat()
    rel = relatorio(desde, cont, novas, fundidas, revisar, extrair.chamadas, len(fila) > args.max)
    if args.seco:
        print(rel)
    else:
        gravar(base, est, rel)
        log.info("Base: %d linhas (%d novas, %d fundidas). Arquivo: %s", len(base), len(novas), len(fundidas), ARQ_BASE)


# ----------------------------------------------------------------------------- modo sem custo
GN_STATUS = {"ok": 0, "falha": 0}
GN_SOCS = "CAESEwgDEgk0ODE3Nzk3MjQaAmVuIAEaBgiA_LyaBg"   # registro de consentimento: evita a tela de cookies do Google


def _gn_id(url: str):
    m = re.search(r"news\.google\.com/(?:rss/)?(?:articles|read)/([^?/#]+)", url or "")
    return m.group(1) if m else None


def _resolver_gnews(url: str, http: "Http") -> str:
    """Converte link do Google Notícias no endereço real da matéria, sem pacotes externos.
    1) abre a página do artigo e lê a assinatura (data-n-a-sg) e o carimbo (data-n-a-ts);
    2) consulta o serviço batchexecute do Google, que devolve a URL do veículo."""
    gid = _gn_id(url)
    if not gid:
        return url
    try:
        ts = sig = None
        for base in ("https://news.google.com/articles/", "https://news.google.com/rss/articles/"):
            r = http.get(base + gid, cookies={"SOCS": GN_SOCS})
            if not r:
                continue
            el = BeautifulSoup(r.text, "html.parser").find(attrs={"data-n-a-sg": True})
            if el:
                ts, sig = el.get("data-n-a-ts"), el.get("data-n-a-sg")
                break
        if ts and sig:
            req = ["Fbv4je", '["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
                             f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{gid}",{ts},"{sig}"]']
            resp = http.s.post("https://news.google.com/_/DotsSplashUi/data/batchexecute",
                               data="f.req=" + quote_plus(json.dumps([[req]])),
                               headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
                               cookies={"SOCS": GN_SOCS}, timeout=25)
            dados = json.loads(resp.text.split("\n\n")[1])[:-2]
            real = json.loads(dados[0][2])[1]
            if real and real.startswith("http"):
                GN_STATUS["ok"] += 1
                return real
    except Exception as e:
        log.debug("gnews %s: %s", gid, e)
    GN_STATUS["falha"] += 1
    return url


def testar_gnews():
    """Autoteste: pega 3 links reais do Google Notícias e tenta convertê-los."""
    http = Http()
    r = http.get("https://news.google.com/rss/search?q=" + quote_plus("PRF apreende drogas") + "&hl=pt-BR&gl=BR&ceid=BR:pt-419")
    if not r:
        print("AUTOTESTE: não foi possível ler o RSS do Google Notícias.")
        return
    links = [it.findtext("link") for it in ET.fromstring(r.content).iter("item")][:3]
    for u in links:
        real = _resolver_gnews(u, http)
        print(("OK    " if "news.google.com" not in real else "FALHA ") + real[:120])
    print(f"AUTOTESTE Google Notícias: {GN_STATUS['ok']} de {len(links)} convertidos.")


def extrair_texto(html: str) -> str:
    texto = trafilatura.extract(html, include_comments=False) if trafilatura else None
    if not texto:
        soup = BeautifulSoup(html, "html.parser")
        corpo = soup.find("article") or soup.find(id="content") or soup.body or soup
        texto = "\n".join(t for p in corpo.find_all("p") if len(t := p.get_text(" ", strip=True)) > 40)
    return re.sub(r"\s+", " ", texto or "").strip()


def _ja_na_base(texto: str, data_pub, substancias: list, base: list):
    """Devolve o evento da base que a notícia provavelmente repete (mesma substância, cidade citada, data próxima)."""
    if not data_pub:
        return None
    t = sem_acento(texto)
    for r in base:
        if r["substancia"] not in substancias:
            continue
        mun = sem_acento(r.get("municipio", ""))
        if len(mun) < 4 or mun.startswith("divers") or mun not in t:
            continue
        dr = para_data(r["data"])
        if dr and abs((data_pub - dr).days) <= 5:
            return r["evento_id"]
    return None


def modo_links(http, fila, est, desde, cont, seco, base):
    """Sem API: descobre, descarta o que já está na base, lê um trecho e acumula em links/pendentes.(json|md)."""
    pend = json.loads(PEND_JSON.read_text("utf-8")) if PEND_JSON.exists() else []
    ja = {p["url"] for p in pend} | {p.get("url_original") for p in pend}
    novos, repetidos = [], []
    for c in fila:
        url = _resolver_gnews(c["url"], http)
        if url in ja or c["url"] in ja or url in est["urls_vistas"]:
            continue
        ja.add(url)
        c = {**c, "tipo": tipo_gov(url, c.get("fonte", ""), c["tipo"])}
        dp = c.get("data_pub")
        base_txt = f"{c['titulo']} {c['resumo']}"
        subs = [k for k, (_, rx) in SUBSTANCIAS.items() if re.search(rx, base_txt, re.I)]
        dup = _ja_na_base(base_txt, dp, subs, base)
        trecho, txt = "", ""
        ice = bool(RE_ICE.search(base_txt))
        if c.get("ler_corpo") and "news.google.com" in url:
            continue                                   # título genérico sem texto legível: descarta
        if not dup and "news.google.com" not in url:
            r = http.get(url)
            if r:
                txt = extrair_texto(r.text)
                if c.get("ler_corpo"):
                    if not RE_SUBST.search(txt[:8000]):   # título genérico: só fica se o texto citar substância monitorada
                        continue
                    if c.get("orgao_no_corpo") and not RE_ORGAO.search(txt[:8000]):   # sem órgão federal no texto
                        continue
                    m = RE_SUBST.search(txt[:8000])
                    trecho = txt[max(0, m.start() - 250): m.start() + 350]
                else:
                    trecho = txt[:600]
                ice = ice or bool(RE_ICE.search(txt[:5000]))
                subs = subs or [k for k, (_, rx) in SUBSTANCIAS.items() if re.search(rx, txt[:3000], re.I)]
                subs = subs or [k for k, (_, rx) in SUBSTANCIAS.items() if re.search(rx, txt[:8000], re.I)]
                dup = _ja_na_base(f"{base_txt} {txt[:3000]}", dp, subs, base)
            elif c.get("ler_corpo"):
                continue
        if subs and set(subs) <= {"Anfetamina (rebite)"}:      # só rebite: precisa de 100 comprimidos ou mais
            q = qtd_rebite(f"{base_txt} {txt[:8000]}")
            if q is not None and q < MIN_REBITE:
                cont["rebite_pequeno"] = cont.get("rebite_pequeno", 0) + 1
                continue
        fato, alerta_dt = data_do_fato(f"{base_txt} {txt}", dp)
        item = {"url": url, "url_original": c["url"], "titulo": c["titulo"],
                "data_pub": dp.isoformat() if dp else "", "fonte": c["fonte"], "tipo": c["tipo"],
                "substancias": subs, "trecho": trecho, "alerta_ice": ice,
                "data_fato": fato.isoformat() if fato else "", "alerta_data": alerta_dt or "",
                "titulo_generico": bool(c.get("ler_corpo")),
                **dict(zip(("rota_origem", "rota_destino"), rota_do_texto(f"{base_txt} {txt[:5000]}"))), "descoberto_em": date.today().isoformat()}
        if dup:
            item["evento_base"] = dup
            repetidos.append(item)
        else:
            novos.append(item)
    # casos novos com uma única fonte: procura outras matérias sobre o mesmo caso
    feitos = 0
    for g in agrupar(novos):
        if len(g) > 1 or feitos >= MAX_COMPLEMENTAR:
            continue
        h = g[0]; feitos += 1
        for f in fontes_complementares(http, h["titulo"], para_data(h["data_pub"]), ja | set(est["urls_vistas"]),
                                       locais=lugares(f"{h['titulo']} {h.get('trecho', '')[:400]}")):
            ja.add(f["url"])
            novos.append({**h, "url": f["url"], "url_original": f["url"], "titulo": f["titulo"], "fonte": f["fonte"],
                          "tipo": "Imprensa", "trecho": "", "complementar": True, "grupo_de": h["url"]})
    log.info("Busca complementar: %d casos consultados.", feitos)
    if cont.get("rebite_pequeno"):
        log.info("Rebite abaixo de %d comprimidos: %d notícias descartadas.", MIN_REBITE, cont["rebite_pequeno"])
    pend += novos
    extras = json.loads(EXTRA_JSON.read_text("utf-8")) if EXTRA_JSON.exists() else {}
    for r in repetidos:                      # notícia de caso já registrado = fonte extra desse caso
        lst = extras.setdefault(r["evento_base"], [])
        if r["url"] not in {x["url"] for x in lst}:
            lst.append({"url": r["url"], "titulo": r["titulo"], "fonte": r["fonte"]})
    vistos = {n["url_original"] for n in novos + repetidos} | {n["url"] for n in novos + repetidos}
    est["urls_vistas"] = sorted(set(est["urls_vistas"]) | vistos)
    est["ultima_execucao"] = date.today().isoformat()
    md = _pendentes_md(pend, extras)
    log.info("Links: %d novos; %d descartados por já estarem no painel; %d pendentes no total (desde %s).",
             len(novos), len(repetidos), len(pend), desde)
    log.info("Google Notícias: %d links convertidos, %d falhas.", GN_STATUS["ok"], GN_STATUS["falha"])
    if seco:
        print(md)
        return
    DIR_LINKS.mkdir(exist_ok=True)
    PEND_JSON.write_text(json.dumps(pend, ensure_ascii=False, indent=1), "utf-8")
    PEND_MD.write_text(md, "utf-8")
    EXTRA_JSON.write_text(json.dumps(extras, ensure_ascii=False, indent=1), "utf-8")
    if repetidos:  # registro do que foi descartado, para auditoria
        arq = DIR_LINKS / "descartados_ja_no_painel.json"
        antigos = json.loads(arq.read_text("utf-8")) if arq.exists() else []
        arq.write_text(json.dumps((antigos + repetidos)[-2000:], ensure_ascii=False, indent=1), "utf-8")
    est["urls_vistas"] = est["urls_vistas"][-30000:]
    ARQ_ESTADO.parent.mkdir(parents=True, exist_ok=True)
    ARQ_ESTADO.write_text(json.dumps(est, ensure_ascii=False, indent=1), "utf-8")


_PARADAS = set("de da do das dos em no na nos nas com por para e o a os as um uma apos sobre mais que pela pelo ao".split())


def _palavras(t: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", sem_acento(t)) if len(w) > 2 and w not in _PARADAS}


_NAO_LUGAR = set(sem_acento(w) for w in """policia federal rodoviaria receita civil militar prf pf pm pmrn pmce
    correios brasil operacao delegacia denarc ficco justica ministerio governo estado secretaria aeroporto internacional
    rodovia br""".split())
RE_LUGAR = re.compile(r"\b(?:em|de|no|na|para)\s+((?:[A-ZÀ-Ý][\wÀ-ÿ'-]+)(?:\s+(?:d[aeo]s?\s+)?[A-ZÀ-Ý][\wÀ-ÿ'-]+)*)")


def lugares(t: str) -> set:
    """Nomes de lugar citados ("em Porto Nacional", "no Tocantins"), sem acento e em minúsculas."""
    out = set()
    for m in RE_LUGAR.finditer(t or ""):
        nome = sem_acento(m.group(1)).lower().strip()
        nome = re.sub(r"/[a-z]{2}$", "", nome)
        if nome and nome.split()[0] not in _NAO_LUGAR and len(nome) > 3:
            out.add(nome)
    return out


def agrupar(pend: list) -> list:
    """Junta notícias do mesmo caso: substância em comum, datas a até 3 dias e (títulos parecidos ou mesmo lugar).
    Fontes achadas pela busca complementar ficam sempre no grupo do caso que as originou."""
    grupos, por_url = [], {}
    for p in sorted(pend, key=lambda x: (x.get("complementar", False), x["tipo"] != "Oficial", x["data_pub"] or "")):
        if p.get("grupo_de") in por_url:
            por_url[p["grupo_de"]].append(p)
            por_url[p["url"]] = por_url[p["grupo_de"]]
            continue
        wp, dp = _palavras(p["titulo"] + " " + p.get("trecho", "")[:200]), para_data(p["data_pub"])
        lp = lugares(p["titulo"] + " " + p.get("trecho", "")[:400])
        alvo = None
        for g in grupos:
            h = g[0]
            dh = para_data(h["data_pub"])
            if dp and dh and abs((dp - dh).days) > 3:
                continue
            if set(p["substancias"]) and set(h["substancias"]) and not set(p["substancias"]) & set(h["substancias"]):
                continue
            wh = _palavras(h["titulo"] + " " + h.get("trecho", "")[:200])
            if wp and wh and len(wp & wh) / len(wp | wh) >= 0.3:
                alvo = g
                break
            fd = [para_data(x.get("data_fato") or x["data_pub"]) for x in (p, h)]
            mesma_data = fd[0] and fd[1] and abs((fd[0] - fd[1]).days) <= 1
            if mesma_data and lp and lp & lugares(h["titulo"] + " " + h.get("trecho", "")[:400]) \
                    and set(p["substancias"]) & set(h["substancias"]):
                alvo = g
                break
        (alvo.append(p) if alvo else grupos.append([p]))
        por_url[p["url"]] = alvo or grupos[-1]
    return grupos


def _pendentes_md(pend: list, extras: dict | None = None) -> str:
    extras = extras or {}
    grupos = agrupar(pend)
    grupos.sort(key=lambda g: max(x["data_pub"] or "" for x in g), reverse=True)
    L = [f"# Notícias candidatas — {len(grupos)} casos, {len(pend)} links (atualizado em {datetime.now():%d/%m/%Y %H:%M})", "",
         "Cole este conteúdo no chat do Claude e peça: “extraia as apreensões destes casos e atualize o painel”.",
         "Notícias sobre casos que já estão no painel foram descartadas automaticamente.", ""]
    for i, g in enumerate(grupos, 1):
        h = g[0]
        dt = para_data(h["data_pub"])
        L.append(f"## {i}. {dt:%d/%m/%Y} · {h['titulo']}" if dt else f"## {i}. s/d · {h['titulo']}")
        L.append(f"Substâncias citadas: {', '.join(h['substancias']) or '—'} · {len(g)} fonte(s)")
        rotas = {(p.get("rota_origem"), p.get("rota_destino")) for p in g if p.get("rota_origem") or p.get("rota_destino")}
        for o, dd in sorted(rotas, key=str):
            L.append(f"Rota citada: origem {o or '—'} → destino {dd or '—'}")
        fatos = sorted({p["data_fato"] for p in g if p.get("data_fato") and p["data_fato"] != p.get("data_pub")})
        if fatos:
            L.append("Data do fato segundo o texto: " + ", ".join(f"{para_data(f):%d/%m/%Y}" for f in fatos))
        for a in sorted({p["alerta_data"] for p in g if p.get("alerta_data")}):
            L.append(f"**⚠️ {a}**")
        if any(p.get("titulo_generico") for p in g):
            L.append("_Título genérico: a substância aparece só no corpo da notícia (trecho abaixo)._")
        if any(p.get("alerta_ice") for p in g):
            L.append(f"**⚠️ {AVISO_ICE} Verificar manualmente antes de incluir.**")
        if h.get("trecho"):
            L.append(f"> {h['trecho']}")
        for p in g:
            L.append(f"- [{p['tipo'].replace('Oficial-outro', 'Oficial (outro órgão)')}{' · busca complementar' if p.get('complementar') else ''}] {p['fonte']}: {p['url']}")
        L.append("")
    if extras:
        L += ["---", f"# Fontes extras para casos já no painel ({sum(len(v) for v in extras.values())} links)", "",
              "Acrescentar como fontes adicionais (com link) dos casos indicados.", ""]
        for eid in sorted(extras):
            L.append(f"## {eid}")
            L += [f"- {x['fonte']}: {x['url']}  ({x['titulo']})" for x in extras[eid]]
            L.append("")
    return "\n".join(L)


# ----------------------------------------------------------------------------- fontes complementares
PALAVRA_SUB = {"Ecstasy/MDMA": "ecstasy", "Metanfetamina": "metanfetamina", "Anfetamina (rebite)": "rebite",
               "LSD": "LSD", "Selos de composição indefinida": "selos", "Cetamina": "cetamina", "GHB": "GHB",
               "Outras sintéticas": "drogas sintéticas", "Acetato de etila": "acetato de etila", "Helional": "helional",
               "Safrol": "safrol", "Outro precursor": "insumo químico",
               "2C-B / tusi": "tusi", "Catinonas sintéticas": "mefedrona", "Canabinoides sintéticos": "maconha sintética",
               "Opioides sintéticos": "fentanil", "DMT": "DMT", "Benzodiazepínicos": "clonazepam",
               "Efedrina/pseudoefedrina": "efedrina", "P2P/BMK/PMK": "BMK", "Piperonal": "piperonal",
               "Anidrido acético": "anidrido acético", "Permanganato de potássio": "permanganato",
               "Solventes (acetona/tolueno)": "acetona"}
ORG_CURTO = {PF: '"Polícia Federal"', PRF: "PRF", RF: '"Receita Federal"'}


def _gn_busca(http, consulta: str, ini: date, fim: date) -> list:
    q = f"{consulta} after:{ini.isoformat()} before:{fim.isoformat()}"
    r = http.get(f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=pt-BR&gl=BR&ceid=BR:pt-419")
    if not r:
        return []
    try:
        raiz = ET.fromstring(r.content)
    except ET.ParseError:
        return []
    out = []
    for it in raiz.iter("item"):
        src = it.find("source")
        out.append({"link": it.findtext("link"), "titulo": re.sub(r"\s+-\s+[^-]+$", "", it.findtext("title") or ""),
                    "data": para_data(it.findtext("pubDate")),
                    "fonte": urlparse(src.get("url")).netloc.replace("www.", "") if src is not None and src.get("url") else ""})
    return out


def fontes_complementares(http, titulo: str, data_pub, excluir: set, max_n: int = 3, locais: set | None = None) -> list:
    """Outras matérias sobre o mesmo caso: busca pelas palavras do título, em ±3 dias, e exige título parecido
    e o mesmo lugar (município/estado) citado. Título sem lugar identificável = genérico demais: não busca."""
    if not data_pub or not locais:
        return []
    alvo = _palavras(titulo)
    chave = sorted((w for w in alvo if not w.isdigit()), key=len, reverse=True)[:5]
    if len(chave) < 3:
        return []
    out = []
    for it in _gn_busca(http, " ".join(chave), data_pub - timedelta(days=3), data_pub + timedelta(days=4)):
        w = _palavras(it["titulo"])
        if not w or len(w & alvo) / len(w | alvo) < 0.3:
            continue
        if not (locais & lugares(it["titulo"]) or any(l in sem_acento(it["titulo"]).lower() for l in locais)):
            continue                                   # outro município: caso diferente
        url = _resolver_gnews(it["link"], http)
        if "news.google.com" in url or url in excluir or url in {x["url"] for x in out}:
            continue
        out.append({"url": url, "titulo": it["titulo"], "fonte": it["fonte"] or urlparse(url).netloc.replace("www.", "")})
        if len(out) >= max_n:
            break
    return out


def completar_fontes(seco: bool = False, max_casos: int = 80):
    """Procura 2ª (e 3ª) fonte para os casos do painel que têm só um link. Resultado vai para links/pendentes.md."""
    base, est = carregar()
    http = Http()
    extras = json.loads(EXTRA_JSON.read_text("utf-8")) if EXTRA_JSON.exists() else {}
    eventos = {}
    for r in base:
        eventos.setdefault(r["evento_id"], r)
    feitos = achados = 0
    for eid, r in sorted(eventos.items(), key=lambda x: x[1]["data"], reverse=True):
        urls = {r.get("fonte_url")} | {f["url"] if isinstance(f, dict) else f for f in r.get("fontes_extra", []) + r.get("fontes_secundarias", [])}
        urls |= {x["url"] for x in extras.get(eid, [])}
        urls.discard(None)
        mun = r.get("municipio", "")
        if len(urls) >= 2 or len(mun) < 3 or sem_acento(mun).startswith("divers") or feitos >= max_casos:
            continue
        feitos += 1
        d = para_data(r["data"])
        consulta = f'{PALAVRA_SUB.get(r["substancia"], "")} "{mun}" {ORG_CURTO.get(r["instituicao"], "")}'
        rx_sub = SUBSTANCIAS.get(r["substancia"], ("", r"."))[1]
        for it in _gn_busca(http, consulta, d - timedelta(days=3), d + timedelta(days=6)):
            t = it["titulo"]
            if sem_acento(mun) not in sem_acento(t) or not re.search(rx_sub + r"|apreen|droga", t, re.I):
                continue
            url = _resolver_gnews(it["link"], http)
            if "news.google.com" in url or url in urls:
                continue
            urls.add(url); achados += 1
            extras.setdefault(eid, []).append({"url": url, "titulo": t, "fonte": it["fonte"] or urlparse(url).netloc.replace("www.", "")})
            if len(urls) >= 3:
                break
    log.info("Completar fontes: %d casos consultados; %d links encontrados.", feitos, achados)
    pend = json.loads(PEND_JSON.read_text("utf-8")) if PEND_JSON.exists() else []
    md = _pendentes_md(pend, extras)
    if seco:
        print(md); return
    DIR_LINKS.mkdir(exist_ok=True)
    EXTRA_JSON.write_text(json.dumps(extras, ensure_ascii=False, indent=1), "utf-8")
    PEND_JSON.write_text(json.dumps(pend, ensure_ascii=False, indent=1), "utf-8")
    PEND_MD.write_text(md, "utf-8")


def limpar_pendentes():
    """Arquiva a lista entregue e começa uma nova (as URLs continuam em estado.json e não voltam)."""
    if not PEND_JSON.exists() and EXTRA_JSON.exists():
        PEND_JSON.write_text("[]", "utf-8")
    if not PEND_JSON.exists():
        log.info("Nada a limpar.")
        return
    arq = DIR_LINKS / "entregues"
    arq.mkdir(parents=True, exist_ok=True)
    carimbo = f"{datetime.now():%Y-%m-%d_%H%M}"
    PEND_JSON.rename(arq / f"pendentes_{carimbo}.json")
    if EXTRA_JSON.exists():
        EXTRA_JSON.rename(arq / f"fontes_extras_{carimbo}.json")
    if PEND_MD.exists():
        PEND_MD.rename(arq / f"pendentes_{carimbo}.md")
    for f in (PEND_LABS_JSON, PEND_LABS_MD):          # laboratórios também começam lista nova
        if f.exists():
            f.rename(arq / f"{f.stem}_{carimbo}{f.suffix}")
    log.info("Pendentes arquivados em %s", arq)


def relatorio(desde, cont, novas, fundidas, revisar, chamadas, truncado):
    L = [f"# Coleta de {datetime.now():%d/%m/%Y %H:%M}", "",
         f"Período: desde {desde:%d/%m/%Y}. Descobertas: {cont['descobertas']}; candidatas: {cont['candidatas']}; "
         f"lidas: {cont['lidas']}; irrelevantes: {cont['irrelevantes']}; chamadas à API: {chamadas}.", ""]
    if truncado:
        L += ["**Atenção:** limite de leitura atingido (--max); rode de novo para continuar.", ""]
    L += [f"## Novas ({len(novas)})"] + [
        f"- {n['data_br']} · {n['instituicao']} · {n['local']} · {n['substancia']} · {n['quantidade']} · "
        f"presos: {n['presos_qtd']} · [{n['fonte_nome']}]({n['fonte_url']})" for n in novas] + [""]
    L += [f"## Atualizadas por outra fonte ({len(fundidas)})"] + [
        f"- {f['id']} · {f['local']} · {f['substancia']} (+ fonte)" for f in fundidas] + [""]
    if revisar:
        L += [f"## Para revisar ({len(revisar)})"] + [f"- {r['id']} · {r['fonte_url']}" for r in revisar]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--desde", help="data inicial AAAA-MM-DD (padrão: última execução − 3 dias)")
    ap.add_argument("--ate", help="data final AAAA-MM-DD (para cargas retroativas; padrão: hoje)")
    ap.add_argument("--padronizar-municipios", action="store_true",
                    help="confere os municípios da base na tabela do IBGE e grava dados/municipios_mapa.json")
    ap.add_argument("--fontes", default=",".join(FONTES), help=f"lista separada por vírgulas: {','.join(FONTES)}")
    ap.add_argument("--max", type=int, default=400, help="máximo de notícias lidas por execução")
    ap.add_argument("--sem-llm", action="store_true", help="não usar a API (extração heurística)")
    ap.add_argument("--seco", action="store_true", help="não gravar; só mostrar o relatório")
    ap.add_argument("--so-links", action="store_true",
                    help="sem custo: só descobre e filtra; acumula as candidatas em links/pendentes.md")
    ap.add_argument("--limpar-pendentes", action="store_true", help="arquiva links/pendentes.* e encerra")
    ap.add_argument("--completar-fontes", action="store_true", help="procura 2ª fonte para casos do painel com um só link")
    ap.add_argument("--testar-gnews", action="store_true", help="autoteste da conversão de links do Google Notícias")
    ap.add_argument("-v", "--verboso", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verboso else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    global DATA_FIM
    DATA_FIM = para_data(args.ate) if args.ate else None
    if args.padronizar_municipios:
        padronizar_municipios()
    elif args.testar_gnews:
        testar_gnews()
    elif args.completar_fontes:
        completar_fontes(args.seco)
    elif args.limpar_pendentes:
        limpar_pendentes()
    else:
        executar(args)


if __name__ == "__main__":
    main()
