"""Rotas do painel: publicações (DJEN) e processos (DataJud).

GET /api/publicacoes?parte=&advogado=&oab=&uf=&processo=&tribunal=&ano=&mes=&limite=
GET /api/processos?numeros=n1,n2,...
GET /api/saude
"""

import calendar
from concurrent.futures import ThreadPoolExecutor
import re
import time
from collections.abc import Callable
from datetime import date

from ..teses.djen import BASE as DJEN_BASE
from ..teses.djen import AcessoBloqueado, ClienteDJEN, ErroDJEN, _http_get
from ..teses.classificador import analisar_sentenca, tema_seguro
from ..teses.texto import limpar_html
from .datajud import ClienteDataJud, ErroDataJud

UFS = {"AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA", "PB", "PR", "PE",
       "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SE", "SP", "TO"}
TEXTO_MAX = 6000
PAGINAS_PADRAO, PAGINAS_MAX = 20, 50


class ErroPedido(ValueError):
    """Filtro inválido (HTTP 400)."""


def _djen_padrao() -> ClienteDJEN:
    # Poucas tentativas e pausa curta: a consulta responde a uma pessoa esperando na tela.
    return ClienteDJEN(itens_por_pagina=100, pausa=0.3,
                       buscar=lambda url: _http_get(url, tentativas=6, timeout=40, espera=1.5))


def periodo(ano: str | None, mes: str | None, hoje: date | None = None) -> tuple[date, date]:
    hoje = hoje or date.today()
    try:
        a = int(ano) if ano else hoje.year
        m = int(mes) if mes else None
    except ValueError as e:
        raise ErroPedido("Ano e mês devem ser números.") from e
    if not 2000 <= a <= hoje.year or (m is not None and not 1 <= m <= 12):
        raise ErroPedido("Ano ou mês fora do intervalo.")
    if m:
        inicio, fim = date(a, m, 1), date(a, m, calendar.monthrange(a, m)[1])
    else:
        inicio, fim = date(a, 1, 1), date(a, 12, 31)
    if inicio > hoje:
        raise ErroPedido("O período escolhido ainda não começou.")
    return inicio, min(fim, hoje)


def _data_iso(item: dict) -> str:
    bruto = str(item.get("data_disponibilizacao") or item.get("datadisponibilizacao") or "")[:10]
    if "/" in bruto:
        d, m, a = bruto.split("/")
        return f"{a}-{m}-{d}"
    return bruto


def normalizar(item: dict) -> dict:
    """Comunicação do DJEN no formato enxuto usado pela tela."""
    advogados = []
    for da in item.get("destinatarioadvogados") or []:
        adv = da.get("advogado") or {}
        if adv.get("nome"):
            advogados.append({"nome": adv["nome"], "oab": str(adv.get("numero_oab") or ""),
                              "uf": adv.get("uf_oab") or ""})
    texto = limpar_html(item.get("texto"))
    sentenca = analisar_sentenca(item.get("tipoDocumento"), texto)  # antes de encurtar: o dispositivo fica no fim
    return {
        "id": item.get("id"),
        "data": _data_iso(item),
        "tribunal": item.get("siglaTribunal"),
        "orgao": item.get("nomeOrgao"),
        "classe": item.get("nomeClasse"),
        "tipo_documento": item.get("tipoDocumento"),
        "tipo_comunicacao": item.get("tipoComunicacao"),
        "meio": item.get("meiocompleto") or item.get("meio"),
        "processo": re.sub(r"\D", "", str(item.get("numero_processo") or "")),
        "processo_mascara": item.get("numeroprocessocommascara"),
        "link": item.get("link"),
        "hash": item.get("hash"),
        "partes": [{"nome": d.get("nome"), "polo": (d.get("polo") or "").upper()[:1]}
                   for d in item.get("destinatarios") or [] if d.get("nome")],
        "advogados": advogados,
        "sentenca": sentenca,
        "seguro": tema_seguro(texto),
        "texto": texto[:TEXTO_MAX],
        "texto_cortado": len(texto) > TEXTO_MAX,
    }


# O DJEN recusou (429) a página 41 com 100 itens por página. Se o teto for de páginas e não de resultados,
# páginas de 1.000 itens alcançam mais; "teto" permite medir isso sem nova publicação.
TETO_RESULTADOS_DJEN = 4000


def coletar(cli: ClienteDJEN, filtros: dict, inicio: date, fim: date, limite: int) -> tuple[list[dict], int, bool]:
    """Busca o período inteiro; se passar do teto de paginação do DJEN, divide o período ao meio e repete."""
    f = {**filtros, "dataDisponibilizacaoInicio": inicio.isoformat(), "dataDisponibilizacaoFim": fim.isoformat()}
    teto_resultados = getattr(cli, "teto_resultados", TETO_RESULTADOS_DJEN)
    _, total, _ = cli.consultar(f, max_paginas=1)
    if total > teto_resultados and fim > inicio:
        meio = date.fromordinal(inicio.toordinal() + (fim - inicio).days // 2)
        a, ta, xa = coletar(cli, filtros, inicio, meio, limite)
        b, tb, xb = coletar(cli, filtros, date.fromordinal(meio.toordinal() + 1), fim, limite)
        return a + b, ta + tb, xa or xb
    teto = -(-teto_resultados // cli.itens_por_pagina)
    return cli.consultar(f, max_paginas=min(limite, teto), paralelo=getattr(cli, "paralelo", 3))


def publicacoes(params: dict, djen: Callable[[], ClienteDJEN] = _djen_padrao) -> dict:
    parte = (params.get("parte") or "").strip()
    advogado = (params.get("advogado") or "").strip()
    oab = re.sub(r"\D", "", params.get("oab") or "")
    uf = (params.get("uf") or "").strip().upper()
    processo = re.sub(r"\D", "", params.get("processo") or "")
    tribunal = (params.get("tribunal") or "").strip().upper()
    if not (parte or advogado or oab or processo):
        raise ErroPedido("Informe ao menos um filtro: nome da parte, nome do advogado, OAB ou número do processo.")
    if uf and uf not in UFS:
        raise ErroPedido("UF da OAB inválida.")
    if processo and len(processo) != 20:
        raise ErroPedido("O número do processo deve ter 20 dígitos.")
    try:
        limite = min(int(params.get("limite") or PAGINAS_PADRAO), PAGINAS_MAX)
    except ValueError as e:
        raise ErroPedido("Limite inválido.") from e

    if params.get("inicio") or params.get("fim"):
        # Intervalo livre (AAAA-MM-DD): permite janelas menores que um mês quando o volume passa do teto do DJEN.
        try:
            inicio = date.fromisoformat(params.get("inicio") or params.get("fim"))
            fim = date.fromisoformat(params.get("fim") or params.get("inicio"))
        except ValueError as e:
            raise ErroPedido("Datas de início e fim devem estar no formato AAAA-MM-DD.") from e
        if fim < inicio or (fim - inicio).days > 366:
            raise ErroPedido("Intervalo de datas inválido (máximo de um ano).")
    else:
        inicio, fim = periodo(params.get("ano"), params.get("mes"))
    filtros = {
        "nomeParte": parte, "nomeAdvogado": advogado, "numeroOab": oab, "ufOab": uf,
        "numeroProcesso": processo, "siglaTribunal": tribunal,
        "dataDisponibilizacaoInicio": inicio.isoformat(), "dataDisponibilizacaoFim": fim.isoformat(),
    }
    try:
        por_pagina = min(max(int(params.get("por_pagina") or 100), 1), 1000)
        paralelo = min(max(int(params.get("paralelo") or 3), 1), 6)
    except ValueError as e:
        raise ErroPedido("por_pagina e paralelo devem ser números.") from e
    cli = djen()
    cli.itens_por_pagina = por_pagina
    cli.paralelo = paralelo
    if params.get("teto"):
        cli.teto_resultados = min(int(params["teto"]), 40000)
    t0 = time.monotonic()
    itens, total, truncado = coletar(cli, filtros, inicio, fim, limite)
    # compacto=1 omite o texto; somente=sentencas devolve só as publicações que são sentença (para levantamentos).
    compacto = params.get("compacto") in ("1", "true", "sim")
    so_sentencas = params.get("somente") == "sentencas"
    vistos, saida = set(), []
    for item in itens:
        if item.get("ativo") is False or item.get("id") in vistos:
            continue
        vistos.add(item.get("id"))
        pub = normalizar(item)
        if so_sentencas and not pub["sentenca"]:
            continue
        if compacto:
            for campo in ("texto", "advogados", "hash", "meio", "texto_cortado"):
                pub.pop(campo, None)
        saida.append(pub)
    saida.sort(key=lambda p: (p["data"], p["id"] or 0), reverse=True)
    return {
        "periodo": {"inicio": inicio.isoformat(), "fim": fim.isoformat()},
        "filtros": {k: v for k, v in filtros.items() if v and not k.startswith("data")},
        "total": total,
        "lidos": len(vistos),
        "retornados": len(saida),
        "truncado": truncado,
        "segundos": round(time.monotonic() - t0, 1),
        "itens": saida,
    }


def processos(params: dict, datajud: Callable[[], ClienteDataJud] = ClienteDataJud) -> dict:
    numeros = [re.sub(r"\D", "", n) for n in (params.get("numeros") or "").split(",")]
    numeros = list(dict.fromkeys(n for n in numeros if len(n) == 20))
    if not numeros:
        raise ErroPedido("Informe os números dos processos (20 dígitos), separados por vírgula.")
    if len(numeros) > 100:
        raise ErroPedido("Máximo de 100 processos por consulta.")
    return {"processos": datajud().processos(numeros)}


def djen_processos(params: dict, djen: Callable[[], ClienteDJEN] = _djen_padrao) -> dict:
    """Publicações brutas do DJEN (texto completo) de até 15 processos, para conferência da carteira.

    Devolve {"processos": {numero: [comunicações]}, "erros": {numero: mensagem}}."""
    numeros = [re.sub(r"\D", "", n) for n in (params.get("numeros") or "").split(",")]
    numeros = list(dict.fromkeys(n for n in numeros if len(n) == 20))
    if not numeros:
        raise ErroPedido("Informe os números dos processos (20 dígitos), separados por vírgula.")
    if len(numeros) > 15:
        raise ErroPedido("Máximo de 15 processos por consulta.")
    cli = djen()

    def um(numero: str):
        try:
            itens, _, _ = cli.consultar({"numeroProcesso": numero}, max_paginas=5)
            return numero, itens, None
        except AcessoBloqueado:
            raise
        except ErroDJEN as e:
            return numero, None, str(e)

    processos, erros = {}, {}
    with ThreadPoolExecutor(3) as ex:
        for numero, itens, erro in ex.map(um, numeros):
            if erro:
                erros[numero] = erro
            else:
                processos[numero] = itens
    return {"processos": processos, "erros": erros}


def saude(djen: Callable[[], ClienteDJEN] = _djen_padrao, params: dict | None = None) -> dict:
    """Testa o acesso ao DJEN a partir deste servidor (o CNJ bloqueia IPs fora do Brasil).

    Com ?caderno=AAAA-MM-DD, testa também o download do caderno do TJBA daquele dia."""
    ontem = date.fromordinal(date.today().toordinal() - 1).isoformat()
    if params and params.get("caderno"):
        dia = params["caderno"]
        try:
            bruto = _http_get(f"{DJEN_BASE}/caderno/TJBA/{dia}/D", tentativas=1, timeout=40)
            return {"caderno": "ok", "resposta": bruto[:1500].decode("utf-8", "replace")}
        except AcessoBloqueado:
            return {"caderno": "bloqueado"}
        except ErroDJEN as e:
            return {"caderno": "erro", "detalhe": str(e)}
    try:
        itens, total, _ = djen().consultar({"siglaTribunal": "TJBA", "dataDisponibilizacaoInicio": ontem,
                                            "dataDisponibilizacaoFim": ontem}, max_paginas=2)
        return {"djen": "ok", "teste": f"{total} comunicações do TJBA em {ontem}",
                "paginas_lidas": len(itens)}
    except AcessoBloqueado:
        return {"djen": "bloqueado", "teste": "O DJEN recusou este servidor (bloqueio a IPs fora do Brasil)."}
    except ErroDJEN as e:
        return {"djen": "erro", "teste": str(e)}


def responder(caminho: str, params: dict) -> tuple[int, dict]:
    """Despacha a rota; devolve (status HTTP, corpo JSON)."""
    rota = caminho.rstrip("/").rsplit("/", 1)[-1]
    try:
        if rota == "publicacoes":
            return 200, publicacoes(params)
        if rota == "processos":
            return 200, processos(params)
        if rota == "djen_processos":
            return 200, djen_processos(params)
        if rota == "saude":
            return 200, saude(params=params)
        return 404, {"erro": "Rota não encontrada."}
    except ErroPedido as e:
        return 400, {"erro": str(e)}
    except AcessoBloqueado:
        return 502, {"erro": "O DJEN recusou o acesso deste servidor. O CNJ bloqueia IPs fora do Brasil.",
                     "bloqueado": True}
    except (ErroDJEN, ErroDataJud) as e:
        return 502, {"erro": str(e)}
