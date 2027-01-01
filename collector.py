#!/usr/bin/env python3
"""Recolha do estado das lavandarias Speed Queen (sem base de dados externa).

Corre de 10 em 10 minutos no GitHub Actions. Cada execução:
  1. lê as lojas de stores.csv (nome, cidade, pin);
  2. obtém o estado de cada máquina;
  3. deteta ciclos concluídos (máquina que estava "em_uso" e deixou de estar);
  4. grava data/latest.json (estado atual), acrescenta os ciclos a um CSV por mês
     e atualiza o resumo diário (dia, loja, lavagens, secagens), que é o que
     o dashboard lê.

Só usa a biblioteca padrão do Python, por isso não há nada para instalar.

Fonte dos dados: se existirem os segredos SQ_EMAIL e SQ_PASSWORD, lê as máquinas
reais da app Speed Queen (FONTE = "speedqueen"). Sem eles, usa dados inventados
mas coerentes (FONTE = "simulada"). Os ficheiros simulados têm "_simulado" no
nome, por isso não contaminam as estatísticas reais.

Uso:
  python3 collector.py                 # uma ronda de recolha
  python3 collector.py --resumo        # lavagens/secagens do mês atual
  python3 collector.py --resumo 2026-12
"""

import csv
import json
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import urllib.error, urllib.parse, urllib.request, uuid

# Real quando existirem os segredos SQ_EMAIL e SQ_PASSWORD (GitHub Actions); caso contrário simulada.
SQ_EMAIL = os.environ.get("SQ_EMAIL", "").strip()
SQ_PASSWORD = os.environ.get("SQ_PASSWORD", "").strip()
FONTE = "speedqueen" if (SQ_EMAIL and SQ_PASSWORD) else "simulada"
INTERVALO_MIN = 10

RAIZ = Path(__file__).resolve().parent
LOJAS_CSV = RAIZ / "stores.csv"
PRECOS_CSV = RAIZ / "precos.csv"
DATA = RAIZ / "data"
LATEST = DATA / "latest.json"
SUFIXO = "_simulado" if FONTE == "simulada" else ""
RESUMO = DATA / f"resumo_diario{SUFIXO}.csv"
OCUP_DIA = DATA / f"ocupacao_diaria{SUFIXO}.csv"
OCUP_HORA = DATA / f"movimento_horario{SUFIXO}.csv"
CAMPOS_RESUMO = ["dia", "loja", "lavagens", "secagens", "min_secagem", "receita_eur", "ciclos_sem_preco", "receita_lav_eur", "receita_sec_eur"]
CAMPOS_CICLOS = ["loja", "cidade", "maquina", "tipo", "evento", "registado_em", "minutos_pagos", "modelo", "receita_eur"]
FUSO = ZoneInfo("Europe/Lisbon")

ESTADOS = {"disponivel", "em_uso", "concluido", "fora_servico", "desconhecido"}


# ---------------------------------------------------------------- tempo

def agora_utc() -> datetime:
    # AGORA_TESTE só serve para testar a lógica com datas simuladas.
    falso = os.environ.get("AGORA_TESTE")
    if falso:
        return parse(falso)
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(texto: str) -> datetime:
    return datetime.strptime(texto, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- fonte de dados

API_BASE = "https://api.alliancelslabs.com"
API_HEADERS = {"Content-Type": "application/json", "app": "CUSTOMER_APP_SPEED_QUEEN",
               "x-ref-app": "CUSTOMER_APP", "x-api-key": "4da79517795f579f1717d55b25fb1e9d"}
_SESSAO: dict = {}


def _api(metodo: str, caminho: str, corpo=None, params=None, org=None):
    """Pedido à API da app. Devolve (cabeçalhos, JSON). Levanta RuntimeError com mensagem curta."""
    h = dict(API_HEADERS)
    if _SESSAO.get("token"):
        h["alliancels-auth-token"] = _SESSAO["token"]
    if org or _SESSAO.get("org"):
        h["alliancels-organization-id"] = str(org or _SESSAO["org"])
    q = {"raw": "true", **(params or {})}
    req = urllib.request.Request(f"{API_BASE}{caminho}?{urllib.parse.urlencode(q)}", method=metodo, headers=h,
                                 data=json.dumps(corpo).encode() if corpo is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            txt = r.read().decode("utf-8", "replace")
            return dict(r.headers), (json.loads(txt) if txt else None)
    except urllib.error.HTTPError as e:
        try:
            msg = str(json.loads(e.read().decode("utf-8", "replace")).get("message", ""))
        except Exception:
            msg = ""
        raise RuntimeError(f"HTTP {e.code} em {caminho}: {msg[:100]}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError(f"sem ligação à API ({e})") from None


def _login() -> None:
    cab, corpo = _api("POST", "/auth/login", {"email": SQ_EMAIL, "password": SQ_PASSWORD, "littleDuck": str(uuid.uuid4())})
    token = next((v for k, v in cab.items() if k.lower() == "alliancels-auth-token"), None)
    if not token:
        raise RuntimeError("login sem chave de sessão")
    _SESSAO.update(token=token, org=((corpo or {}).get("organization") or {}).get("id"), salas={})


def _salas_do_pin(pin: str) -> list[dict]:
    """Salas (id e nome) da loja com este PIN. O PIN tem de estar em maiúsculas."""
    if pin.upper() not in _SESSAO["salas"]:
        _, g = _api("GET", "/geoBoundaries", params={"locationNumber": pin.upper()})
        salas = [{"id": str(r["id"]), "nome": r.get("roomName") or "", "org": (g or {}).get("id")}
                 for loc in (g or {}).get("geoBoundaries", []) for r in loc.get("rooms", []) if r.get("id")]
        if not salas:
            raise RuntimeError(f"PIN {pin.upper()} sem salas")
        _SESSAO["salas"][pin.upper()] = salas
    return _SESSAO["salas"][pin.upper()]


ESTADO_API = {"AVAILABLE": "disponivel", "": "disponivel", "COMPLETE": "concluido", "END_OF_CYCLE": "concluido", "CYCLE_COMPLETE": "concluido", "IN_USE": "em_uso", "PARTIAL_VEND": "em_uso",
              "READY_TO_START": "em_uso", "OUT_OF_ORDER": "fora_servico", "ERROR": "fora_servico",
              "UNAVAILABLE": "fora_servico", "OFFLINE": "desconhecido", "NETWORK_ERROR": "desconhecido"}


def _maquina(m: dict) -> dict:
    cs = m.get("currentStatus") or {}
    est = ESTADO_API.get(str(cs.get("statusId") or "").upper(), "desconhecido")
    if m.get("isActive") is False:
        est = "fora_servico"
    seg = cs.get("remainingSeconds")
    tipo = "lavadora" if m.get("isWasher") else "secadora"
    api = str(cs.get("statusId") or "").upper()
    if (tipo == "lavadora" and api == "PARTIAL_VEND") or api == "READY_TO_START":
        est = "disponivel"  # dinheiro em crédito (pagamento parcial, ou pago à espera de carregar em iniciar): a receita só conta quando a máquina arranca
    num = str(m.get("machineNumber") or "").lstrip("0") or str(m.get("id"))
    return {"numero": ("W" if m.get("isWasher") else "D") + num, "tipo": tipo, "estado": est, "estado_api": str(cs.get("statusId") or ""),
            "modelo": (m.get("machineType") or {}).get("typeName"),
            "tempo_restante_min": -(-int(seg) // 60) if est == "em_uso" and isinstance(seg, (int, float)) else None}


def fetch_location_status(pin: str) -> list[dict]:
    """Máquinas da loja com este PIN, com o estado atual (dados reais da app Speed Queen)."""
    for tentativa in (1, 2):
        try:
            if not _SESSAO.get("token"):
                _login()
            res = []
            for sala in _salas_do_pin(pin):
                _, maqs = _api("GET", f"/rooms/{sala['id']}/machines", org=sala.get("org"))
                res += [_maquina(m) for m in (maqs or [])]
            return sorted(res, key=lambda x: (x["tipo"] != "lavadora", int(x["numero"][1:]) if x["numero"][1:].isdigit() else 0))
        except RuntimeError as e:
            if tentativa == 1 and ("HTTP 401" in str(e) or "HTTP 403" in str(e)):
                _SESSAO.clear()  # a sessão expirou: entrar de novo
                continue
            raise
    return []


def simular(loja: dict, anteriores: dict, agora: datetime) -> list[dict]:
    """Simulação coerente: o estado de cada máquina evolui a partir da leitura anterior.
    Só arrancam ciclos novos entre as 7h e as 23h (hora de Lisboa)."""
    aberta = 7 <= agora.astimezone(FUSO).hour < 23
    layout = random.Random(loja["pin"])  # mesma loja = mesmo nº de máquinas
    maquinas = []
    for tipo, prefixo, n in (
        ("lavadora", "W", layout.randint(4, 7)),
        ("secadora", "D", layout.randint(3, 6)),
    ):
        for i in range(1, n + 1):
            numero = f"{prefixo}{i}"
            ant = anteriores.get(numero)
            estado, restante = "disponivel", None
            if ant:
                e, r = ant["estado"], ant.get("tempo_restante_min")
                if e == "em_uso":
                    r = (r or 0) - INTERVALO_MIN
                    if r > 0:
                        estado, restante = "em_uso", r
                    else:
                        estado = "concluido"
                elif e == "fora_servico":
                    estado = "fora_servico" if random.random() < 0.8 else "disponivel"
            if estado == "disponivel" and aberta:
                if random.random() < 0.07:
                    estado = "em_uso"
                    restante = random.randint(25, 45) if tipo == "lavadora" else random.randint(30, 60)
                elif random.random() < 0.005:
                    estado = "fora_servico"
            maquinas.append(
                {"numero": numero, "tipo": tipo, "estado": estado, "tempo_restante_min": restante}
            )
    return maquinas


def obter_leituras(loja: dict, anteriores: dict, agora: datetime) -> list[dict]:
    if FONTE == "simulada":
        leituras = simular(loja, anteriores, agora)
    else:
        leituras = fetch_location_status(loja["pin"])
    for m in leituras:
        if m["estado"] not in ESTADOS:
            m["estado"] = "desconhecido"
        m.setdefault("tempo_restante_min", None)
    return leituras


# ---------------------------------------------------------------- ciclos

def carregar_precos() -> dict:
    """precos.csv: loja,tipo,modelo,preco_eur,minutos_base[,desde,confirmado_em]. 'modelo' vazio vale para todas as
    máquinas desse tipo. Secadora: paga-se por tempo (preço ÷ minutos_base por minuto). Lavadora: preço fixo por ciclo
    (minutos_base vazio). Cada chave pode ter várias linhas com datas 'desde' diferentes: vale a mais recente que já
    tenha começado no dia do pagamento."""
    precos: dict = {}
    if PRECOS_CSV.exists():
        with PRECOS_CSV.open(encoding="utf-8", newline="") as f:
            linhas = [l for l in f if l.strip() and not l.lstrip().startswith("#")]
        for r in csv.DictReader(linhas):
            try:
                chave = (r["loja"].strip(), r["tipo"].strip(), (r.get("modelo") or "").strip())
                precos.setdefault(chave, []).append(((r.get("desde") or "").strip(), float(r["preco_eur"].replace(",", ".")),
                                                    float(r["minutos_base"]) if (r.get("minutos_base") or "").strip() else None))
            except (KeyError, ValueError):
                continue
        for v in precos.values():
            v.sort(key=lambda x: x[0])
    return precos


def _preco_em(precos: dict, loja: str, tipo: str, modelo: str | None, dia: str | None):
    """(preço, minutos_base) em vigor nesse dia (AAAA-MM-DD); sem dia, o mais recente."""
    for chave in ((loja, tipo, modelo or ""), (loja, tipo, "")):
        linhas = precos.get(chave)
        if linhas:
            ok = [l for l in linhas if dia is None or not l[0] or l[0] <= dia]
            if ok:
                return ok[-1][1], ok[-1][2]
            return linhas[0][1], linhas[0][2]
    return None


def receita_ciclo(precos: dict, loja: str, tipo: str, modelo: str | None, minutos_pagos: float, dia: str | None = None) -> float | None:
    p = _preco_em(precos, loja, tipo, modelo, dia)
    if not p:
        return None
    preco, base = p
    if base:  # por tempo (secadoras)
        return round(preco * minutos_pagos / base, 2) if minutos_pagos else None
    return round(preco, 2)


def _base_min(precos: dict, loja: str, tipo: str, modelo: str | None, dia: str | None = None) -> float | None:
    p = _preco_em(precos, loja, tipo, modelo, dia)
    return p[1] if p else None


def _evento(loja: dict, m: dict, evento: str, quando: datetime, minutos, precos: dict) -> dict:
    """Linha de um pagamento: 'inicio' (arrancou um ciclo) ou 'acrescimo' (mais tempo numa secadora)."""
    rec = receita_ciclo(precos, loja["nome"], m["tipo"], m.get("modelo"), minutos, dia_local(iso(quando))) if (minutos or m["tipo"] == "lavadora") else None
    if rec is not None and m["tipo"] == "secadora":
        rec = max(round(rec * 2) / 2, 0.5)  # as moedas dão múltiplos de 0,50 €
    return {"loja": loja["nome"], "cidade": loja["cidade"], "maquina": m["numero"], "tipo": m["tipo"], "evento": evento,
            "registado_em": iso(quando), "minutos_pagos": minutos if (minutos and m["tipo"] == "secadora") else "", "modelo": m.get("modelo") or "", "receita_eur": rec}


def _minutos_arranque(resto, comp, base):
    """Minutos pagos no arranque de uma secadora. O arranque custa pelo menos um bloco. Se o que se vê é compatível com
    k blocos inteiros (cartão), conta-se k blocos; senão há moedas à mistura e conta-se ao minuto (resto + tempo já gasto)."""
    base = base or 0
    if resto is None:
        return None
    if base:
        k0 = max(-(-resto // base), 1)
        for k in (k0, k0 - 1):  # o contador pode mostrar 1-2 min a mais do que o bloco pago (ex.: 37 para 2 blocos de 18)
            # a janela de baixo é o tempo que pode ter passado desde o arranque (= intervalo entre leituras = 2*comp)
            if k >= 1 and k * base - max(2 * comp, 2) <= resto <= k * base + 2:
                return int(k * base)
    return max(round(resto + comp), base)


def processar_ciclos(loja: dict, leituras: list[dict], anteriores: dict, agora: datetime) -> list[dict]:
    """Regista os pagamentos logo que se veem, sem esperar que o ciclo acabe.

    - Máquina que passa a estar em uso: 'inicio' (lavadora: preço fixo; secadora: minutos arredondados
      para cima ao bloco pago, porque a leitura pode ter chegado já com o ciclo a meio).
    - Os minutos que faltam nunca sobem sozinhos. Se subirem entre duas leituras: se o ciclo anterior já teria
      acabado, é um cliente novo (outro 'inicio'); se ainda não, numa secadora é tempo acrescentado ('acrescimo')."""
    novos = []
    precos = carregar_precos()
    for m in leituras:
        ant = anteriores.get(m["numero"], {})
        aberto = ant.get("ciclo_iniciado_em")
        estado = m["estado"]
        resto = m.get("tempo_restante_min")
        base = _base_min(precos, loja["nome"], m["tipo"], m.get("modelo"), dia_local(iso(agora)))

        def bloco(min_):  # secadora: sobe ao bloco pago mais próximo acima
            if m["tipo"] == "secadora" and base and min_:
                return int(-(-min_ // base) * base)
            return min_

        pago = True
        if estado == "em_uso":
            if resto is not None and resto <= 0:  # ao arrancar, a app mostra 0 até carregar o tempo
                resto = None
            ultimo, antes = ant.get("ciclo_ultimo_resto"), ant.get("ultima_leitura_em")
            if not aberto:
                if m["tipo"] == "secadora" and resto is None:
                    pago = False  # sem saber os minutos pagos, espera pela leitura seguinte
                else:
                    # arrancou algures desde a leitura anterior: já gastou, em média, metade desse intervalo
                    interv = (agora - parse(ant["ultima_leitura_em"])).total_seconds() / 60 if ant.get("ultima_leitura_em") else 10
                    comp = min(max(interv, 0), 10) / 2
                    novos.append(_evento(loja, m, "inicio", agora, _minutos_arranque(resto, comp, base), precos))
                aberto = iso(agora)
            else:
                if not ant.get("ciclo_pago"):  # aberto por versões anteriores: paga-se agora (só se foi visto a sério)
                    ini = ant.get("ciclo_min_iniciais")
                    if m["tipo"] != "lavadora" or ini is None or ini >= 15:
                        novos.append(_evento(loja, m, "inicio", parse(aberto), bloco(ini or resto), precos))
                if resto is not None and ultimo is not None and antes:
                    decorrido = (agora - parse(antes)).total_seconds() / 60
                    if m["tipo"] == "lavadora":
                        # O contador da lavadora anda mais devagar que o relógio: só conta como cliente novo
                        # se os minutos SUBIREM de forma clara em relação à leitura anterior.
                        if resto > ultimo + 3:
                            novos.append(_evento(loja, m, "inicio", agora, None, precos))
                            aberto = iso(agora)
                    else:
                        # O contador da secadora anda ao ritmo do relógio (±2 min). Se, depois de descontar o tempo
                        # decorrido, sobrar mais do que isso, foi acrescentado crédito: conta-se ao minuto.
                        esperado = max(ultimo - decorrido, 0)
                        extra = resto - esperado
                        if extra >= 3:
                            if decorrido >= ultimo:  # o anterior já teria acabado: outro cliente
                                comp = min(max(decorrido - ultimo, 0), 10) / 2
                                novos.append(_evento(loja, m, "inicio", agora, _minutos_arranque(resto, comp, base), precos))
                                aberto = iso(agora)
                            else:  # ainda tinha tempo: acrescentaram crédito
                                novos.append(_evento(loja, m, "acrescimo", agora, round(extra), precos))
            m.update(ciclo_iniciado_em=aberto, ciclo_pago=pago,
                     ciclo_ultimo_resto=resto if resto is not None else ant.get("ciclo_ultimo_resto"))
        elif estado in ("disponivel", "concluido", "fora_servico"):
            if aberto and not ant.get("ciclo_pago"):  # acabou antes de ser contado (estado antigo)
                ini = ant.get("ciclo_min_iniciais")
                if m["tipo"] != "lavadora" or ini is None or ini >= 15:
                    novos.append(_evento(loja, m, "inicio", parse(aberto), bloco(ini), precos))
            m["ciclo_iniciado_em"] = None
            m["ciclo_pago"] = False
        else:  # desconhecido: mantém o que havia
            for k in ("ciclo_iniciado_em", "ciclo_pago", "ciclo_min_iniciais", "ciclo_ultimo_resto"):
                if k in ant:
                    m[k] = ant[k]
            if aberto and not ant.get("ciclo_pago"):  # ciclo por pagar de uma versão antiga: regista-se já
                ini = ant.get("ciclo_min_iniciais")
                if m["tipo"] == "lavadora" and (ini is None or ini >= 15):
                    novos.append(_evento(loja, m, "inicio", parse(aberto), None, precos))
                    m["ciclo_pago"] = True
        m["ultima_leitura_em"] = iso(agora)
    return novos


# ---------------------------------------------------------------- ficheiros

def ler_lojas() -> list[dict]:
    if not LOJAS_CSV.exists():
        sys.exit("Falta o ficheiro stores.csv (colunas: nome,cidade,pin).")
    with LOJAS_CSV.open(encoding="utf-8", newline="") as f:
        linhas = [l for l in f if l.strip() and not l.lstrip().startswith("#")]
    lojas = []
    for r in csv.DictReader(linhas):
        loja = {k: (r.get(k) or "").strip() for k in ("nome", "cidade", "pin")}
        if loja["pin"] and loja["nome"]:
            lojas.append(loja)
    nomes = [l["nome"] for l in lojas]
    if len(nomes) != len(set(nomes)):
        sys.exit("Há nomes de lojas repetidos em stores.csv; cada loja precisa de um nome único.")
    return lojas


def carregar_anterior() -> dict:
    if not LATEST.exists():
        return {}
    try:
        dados = json.loads(LATEST.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if dados.get("fonte") != FONTE:  # mudou a fonte: não misturar estados
        return {}
    return {l["nome"]: l for l in dados.get("lojas", [])}


def escrever_json(caminho: Path, dados: dict) -> None:
    tmp = caminho.with_suffix(".tmp")
    tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(caminho)


def dia_local(utc_iso: str) -> str:
    return parse(utc_iso).astimezone(FUSO).strftime("%Y-%m-%d")


def _ler_ciclos(caminho: Path) -> list[dict]:
    """Lê um ficheiro de ciclos, também o formato antigo (uma linha por ciclo acabado) e linhas misturadas."""
    if not caminho.exists():
        return []
    with caminho.open(encoding="utf-8", newline="") as f:
        linhas = list(csv.reader(f))[1:]
    saida = []
    for r in linhas:
        if len(r) == len(CAMPOS_CICLOS):
            saida.append(dict(zip(CAMPOS_CICLOS, r)))
        elif len(r) == 11:  # antigo: loja,cidade,maquina,tipo,iniciado_em,concluido_em,duracao,minutos,prolong,modelo,receita
            saida.append({"loja": r[0], "cidade": r[1], "maquina": r[2], "tipo": r[3], "evento": "inicio", "registado_em": r[4],
                          "minutos_pagos": r[7] if r[3] == "secadora" else "", "modelo": r[9], "receita_eur": r[10]})
    return saida


def _escrever_ciclos(caminho: Path, linhas: list[dict]) -> None:
    tmp = caminho.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS_CICLOS, lineterminator="\n")
        w.writeheader()
        w.writerows(linhas)
    tmp.replace(caminho)


def migrar_secadoras() -> None:
    """Uma só vez: refaz os pagamentos das secadoras (até ao corte) com a regra ao minuto, a partir das leituras guardadas
    em retroativo/secadoras.json. As lavagens não se mexem."""
    marca, feitas_f = "secadoras-v3", DATA / "correcoes_aplicadas.txt"
    feitas = feitas_f.read_text(encoding="utf-8").split() if feitas_f.exists() else []
    fonte = Path(__file__).with_name("retroativo") / "secadoras.json"
    if marca in feitas or SUFIXO or not fonte.exists():
        return
    corte = "2026-12-29T12:15:00Z"
    dados = json.loads(fonte.read_text(encoding="utf-8"))
    ant: dict[str, dict] = {}
    novos: list[dict] = []
    for quando, lojas in dados["leituras"]:
        agora = parse(quando)
        for nome, maquinas in lojas.items():
            leituras = [{"numero": n, "tipo": "secadora", "estado": e, "modelo": mo, "tempo_restante_min": r} for n, e, mo, r in maquinas]
            novos += processar_ciclos({"nome": nome, "cidade": dados["cidades"].get(nome, "")}, leituras, ant.get(nome, {}), agora)
            ant[nome] = {m["numero"]: m for m in leituras}
    por_mes: dict[str, list[dict]] = {}
    for c in novos:
        por_mes.setdefault(dia_local(c["registado_em"])[:7], []).append(c)
    for caminho in sorted(DATA.glob("ciclos-*.csv")):
        mes = caminho.stem.split("-", 1)[1]
        linhas = [c for c in _ler_ciclos(caminho) if not (c["tipo"] == "secadora" and c["registado_em"] < corte)]
        _escrever_ciclos(caminho, sorted(linhas + por_mes.pop(mes, []), key=lambda c: c["registado_em"]))
    for mes, extra in por_mes.items():
        _escrever_ciclos(DATA / f"ciclos-{mes}.csv", sorted(extra, key=lambda c: c["registado_em"]))
    RESUMO.write_text("dia,loja\n", encoding="utf-8")  # força a refazer o resumo a partir dos ciclos
    atualizar_resumo([])
    feitas_f.write_text("\n".join(sorted({*feitas, marca})) + "\n", encoding="utf-8")
    print(f"[MIGRAÇÃO] secadoras refeitas: {len(novos)} pagamentos")


def _renomear_loja(antigo: str, novo: str) -> None:
    """Muda o nome de uma loja em todos os ficheiros de dados; onde a chave fica repetida (ocupação, movimento, resumo) soma as linhas."""
    chaves = {"ocupacao_diaria.csv": ("dia", "loja", "tipo"), "movimento_horario.csv": ("loja", "tipo", "dia_semana", "hora"),
              "resumo_diario.csv": ("dia", "loja")}
    for caminho in sorted(DATA.glob("ciclos-*.csv")):
        linhas = _ler_ciclos(caminho)
        if any(c["loja"] == antigo for c in linhas):
            _escrever_ciclos(caminho, [dict(c, loja=novo) if c["loja"] == antigo else c for c in linhas])
    for nome in ("leituras_recentes.csv", *chaves):
        caminho = DATA / nome
        if not caminho.exists():
            continue
        with caminho.open(encoding="utf-8", newline="") as f:
            leitor = list(csv.reader(f))
        if len(leitor) < 2 or "loja" not in leitor[0]:
            continue
        cab, corpo = leitor[0], leitor[1:]
        i = cab.index("loja")
        if not any(len(r) > i and r[i] == antigo for r in corpo):
            continue
        for r in corpo:
            if len(r) > i and r[i] == antigo:
                r[i] = novo
        if nome in chaves:
            idx = [cab.index(k) for k in chaves[nome]]
            somadas: dict = {}
            for r in corpo:
                k = tuple(r[j] for j in idx)
                if k not in somadas:
                    somadas[k] = list(r)
                else:
                    for j, v in enumerate(r):
                        if j not in idx and v != "":
                            ant = somadas[k][j]
                            tot = float(ant or 0) + float(v)
                            somadas[k][j] = f"{tot:.2f}" if "." in (ant + v) else str(int(tot))
            corpo = list(somadas.values())
        with caminho.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(cab)
            w.writerows(corpo)


def aplicar_correcoes() -> None:
    """correcoes.csv (id,acao,loja,maquina,registado_em): 'apagar' tira um pagamento registado por engano; 'ajustar' (colunas extra minutos,receita) corrige o valor.
    Cada correção aplica-se uma só vez (data/correcoes_aplicadas.txt)."""
    ficheiro = Path(__file__).with_name("correcoes.csv")
    feitas_f = DATA / "correcoes_aplicadas.txt"
    if not ficheiro.exists():
        return
    feitas = set(feitas_f.read_text(encoding="utf-8").split()) if feitas_f.exists() else set()
    with ficheiro.open(encoding="utf-8", newline="") as f:
        pedidos = [r for r in csv.DictReader(l for l in f if l.strip() and not l.lstrip().startswith("#"))]
    for r in pedidos:
        if r.get("id") in feitas or r.get("acao") not in ("apagar", "ajustar", "mover", "apagar_serie", "renomear_loja"):
            continue
        if r["acao"] == "renomear_loja":  # loja = nome antigo, para = nome novo
            _renomear_loja(r["loja"], r["para"])
            print(f"[CORREÇÃO] {r['id']}: {r['loja']} -> {r['para']}")
            feitas.add(r["id"])
            continue
        if r["acao"] == "apagar_serie":  # apaga todos os registos da máquina entre registado_em e para (minutos='acrescimo' só os acréscimos)
            for mes in sorted({dia_local(r["registado_em"])[:7], dia_local(r["para"])[:7]}):
                caminho = DATA / f"ciclos{SUFIXO}-{mes}.csv"
                linhas = _ler_ciclos(caminho)
                sai = [c for c in linhas if c["loja"] == r["loja"] and c["maquina"] == r["maquina"] and r["registado_em"] <= c["registado_em"] <= r["para"]
                       and (r.get("minutos") != "acrescimo" or c["evento"] == "acrescimo")]
                if sai:
                    _escrever_ciclos(caminho, [c for c in linhas if c not in sai])
                    atualizar_resumo(sai, sinal=-1)
                print(f"[CORREÇÃO] {r['id']}: {len(sai)} registos apagados")
            feitas.add(r["id"])
            continue
        caminho = DATA / f"ciclos{SUFIXO}-{dia_local(r['registado_em'])[:7]}.csv"
        linhas = _ler_ciclos(caminho)
        alvo = next((c for c in linhas if (c["loja"], c["maquina"], c["registado_em"]) == (r["loja"], r["maquina"], r["registado_em"])), None)
        if alvo and r["acao"] == "ajustar":  # troca os minutos e a receita do pagamento (colunas minutos,receita)
            novo = dict(alvo, minutos_pagos=r["minutos"], receita_eur=r["receita"])
            linhas[linhas.index(alvo)] = novo
            _escrever_ciclos(caminho, linhas)
            atualizar_resumo([alvo], sinal=-1)
            atualizar_resumo([novo], sinal=1)
            print(f"[CORREÇÃO] {r['id']}: pagamento ajustado")
        elif alvo and r["acao"] == "mover":  # passa o pagamento para outra data/hora (coluna para)
            linhas.remove(alvo)
            _escrever_ciclos(caminho, linhas)
            novo = dict(alvo, registado_em=r["para"])
            destino = DATA / f"ciclos{SUFIXO}-{dia_local(r['para'])[:7]}.csv"
            _escrever_ciclos(destino, _ler_ciclos(destino) + [novo])
            atualizar_resumo([alvo], sinal=-1)
            atualizar_resumo([novo], sinal=1)
            print(f"[CORREÇÃO] {r['id']}: pagamento movido")
        elif alvo:
            linhas.remove(alvo)
            _escrever_ciclos(caminho, linhas)
            atualizar_resumo([alvo], sinal=-1)
            print(f"[CORREÇÃO] {r['id']}: pagamento apagado")
        feitas.add(r["id"])
    feitas_f.write_text("\n".join(sorted(feitas)) + "\n", encoding="utf-8")


def acrescentar_ciclos(novos: list[dict]) -> None:
    """Um ficheiro por mês (ciclos-AAAA-MM.csv), só para consulta e auditoria."""
    por_mes: dict[str, list[dict]] = {}
    for c in novos:
        por_mes.setdefault(dia_local(c["registado_em"])[:7], []).append(c)
    for mes, linhas in por_mes.items():
        caminho = DATA / f"ciclos{SUFIXO}-{mes}.csv"
        _escrever_ciclos(caminho, _ler_ciclos(caminho) + linhas)


def _acumular(tabela: dict, c: dict, sinal: int) -> None:
    """Soma (ou tira, com sinal -1) um pagamento ao resumo: [lavagens, secagens, min_secagem, cent_total, sem_preço, cent_lav, cent_sec]."""
    linha = tabela.setdefault((dia_local(c["registado_em"]), c["loja"]), [0, 0, 0, 0, 0, 0, 0])
    if c["evento"] == "inicio":
        linha[0 if c["tipo"] == "lavadora" else 1] += sinal
    if c["tipo"] == "secadora":
        linha[2] += sinal * int(float(c["minutos_pagos"] or 0))
    if c.get("receita_eur") in (None, ""):
        linha[4] += sinal
    else:
        cent = sinal * round(float(c["receita_eur"]) * 100)
        linha[3] += cent
        linha[5 if c["tipo"] == "lavadora" else 6] += cent


def atualizar_resumo(novos: list[dict], sinal: int = 1) -> None:
    """Resumo diário por loja: é pequeno e é o que o dashboard descarrega.
    Se o ficheiro vier de uma versão sem a divisão lavagens/secagens, refaz-se a partir dos ficheiros de ciclos."""
    tabela: dict[tuple[str, str], list[int]] = {}
    refeito = False
    cabecalho = ""
    if RESUMO.exists():
        with RESUMO.open(encoding="utf-8", newline="") as f:
            cabecalho = f.readline()
    if cabecalho and "receita_lav_eur" in cabecalho:
        with RESUMO.open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                tabela[(r["dia"], r["loja"])] = [int(r["lavagens"]), int(r["secagens"]), int(r.get("min_secagem") or 0),
                                                 round(float(r.get("receita_eur") or 0) * 100), int(r.get("ciclos_sem_preco") or 0),
                                                 round(float(r.get("receita_lav_eur") or 0) * 100), round(float(r.get("receita_sec_eur") or 0) * 100)]
    else:
        refeito = True  # já inclui tudo o que está nos ficheiros de ciclos (os novos também)
        for caminho in sorted(DATA.glob(f"ciclos{SUFIXO}-*.csv")):
            for c in _ler_ciclos(caminho):
                _acumular(tabela, c, 1)
    if not refeito:
        if not novos:
            return
        for c in novos:
            _acumular(tabela, c, sinal)
    tmp = RESUMO.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(CAMPOS_RESUMO)
        for (dia, loja), (lav, sec, mins, cent, sem, cl, cs) in sorted(tabela.items()):
            w.writerow([dia, loja, lav, sec, mins, f"{cent / 100:.2f}", sem, f"{cl / 100:.2f}", f"{cs / 100:.2f}"])
    tmp.replace(RESUMO)


def acumular_ocupacao(lojas_saida: list[dict], agora: datetime) -> None:
    """Conta, a cada leitura, quantas máquinas há e quantas estão em uso (por loja e tipo).
    ocupacao_diaria.csv: por dia. movimento_horario.csv: acumulado por dia da semana e hora (0 = segunda)."""
    local = agora.astimezone(FUSO)
    dia, dow, hora = local.strftime("%Y-%m-%d"), local.weekday(), local.hour
    diaria: dict[tuple, list[int]] = {}
    horaria: dict[tuple, list[int]] = {}
    if OCUP_DIA.exists():
        with OCUP_DIA.open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                try:
                    diaria[(r["dia"], r["loja"], r["tipo"])] = [int(r["leituras"]), int(r["uso"]), int(r["fora"])]
                except (TypeError, ValueError):
                    continue  # linha incompleta: ignora em vez de parar a recolha
    if OCUP_HORA.exists():
        with OCUP_HORA.open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                try:
                    horaria[(r["loja"], r["tipo"], int(r["dia_semana"]), int(r["hora"]))] = [int(r["leituras"]), int(r["uso"])]
                except (TypeError, ValueError):
                    continue
    # uma só vez: junta as leituras anteriores ao início desta contagem (recuperadas do histórico do repositório)
    marca, feitas_f = "ocup-retro-1", DATA / "correcoes_aplicadas.txt"
    feitas = feitas_f.read_text(encoding="utf-8").split() if feitas_f.exists() else []
    retro_d, retro_h = Path(__file__).with_name("retroativo") / "ocupacao_diaria.csv", Path(__file__).with_name("retroativo") / "movimento_horario.csv"
    if marca not in feitas and not SUFIXO and retro_d.exists() and retro_h.exists():
        with retro_d.open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                v = diaria.setdefault((r["dia"], r["loja"], r["tipo"]), [0, 0, 0])
                v[0] += int(r["leituras"]); v[1] += int(r["uso"]); v[2] += int(r["fora"])
        with retro_h.open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                v = horaria.setdefault((r["loja"], r["tipo"], int(r["dia_semana"]), int(r["hora"])), [0, 0])
                v[0] += int(r["leituras"]); v[1] += int(r["uso"])
        feitas_f.write_text("\n".join(sorted({*feitas, marca})) + "\n", encoding="utf-8")
    # uma só vez: a Algoz W3 esteve em "pagamento parcial" (crédito parado, sem ciclo) e foi contada como em uso
    marca2, leit = "ocup-w3-parcial", DATA / "leituras_recentes.csv"
    if marca2 not in feitas and not SUFIXO and leit.exists():
        janelas = (("2026-12-30T14:30:00Z", "2026-12-30T14:38:00Z"), ("2026-12-31T16:10:00Z", "2027-01-01T08:57:00Z"))
        retiradas = 0
        with leit.open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if r["loja"] != "Algoz" or r["maquina"] != "W3" or r["estado"] != "em_uso" or r["resto_min"] not in ("", "0"):
                    continue
                if not any(i <= r["ts"] <= j for i, j in janelas):
                    continue
                lt = parse(r["ts"]).astimezone(FUSO)
                dd = diaria.get((lt.strftime("%Y-%m-%d"), "Algoz", "lavadora"))
                hh = horaria.get(("Algoz", "lavadora", lt.weekday(), lt.hour))
                if dd and hh and dd[1] > 0 and hh[1] > 0:
                    dd[1] -= 1; hh[1] -= 1; retiradas += 1
        print(f"[CORREÇÃO] ocupação: retiradas {retiradas} leituras de pagamento parcial da W3 do Algoz")
        feitas_f.write_text("\n".join(sorted({*feitas, marca2})) + "\n", encoding="utf-8")
    for l in lojas_saida:
        if not l.get("ok"):
            continue
        for m in l["maquinas"]:
            est, t = m["estado"], m["tipo"]
            d = diaria.setdefault((dia, l["nome"], t), [0, 0, 0])
            if est == "fora_servico":
                d[2] += 1
            elif est != "desconhecido":
                h = horaria.setdefault((l["nome"], t, dow, hora), [0, 0])
                d[0] += 1
                h[0] += 1
                if est == "em_uso":
                    d[1] += 1
                    h[1] += 1
    for caminho, campos, linhas in (
        (OCUP_DIA, ["dia", "loja", "tipo", "leituras", "uso", "fora"], [[k[0], k[1], k[2], *v] for k, v in sorted(diaria.items())]),
        (OCUP_HORA, ["loja", "tipo", "dia_semana", "hora", "leituras", "uso"], [[k[0], k[1], k[2], k[3], *v] for k, v in sorted(horaria.items())]),
    ):
        tmp = caminho.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(campos)
            w.writerows(linhas)
        tmp.replace(caminho)


# ---------------------------------------------------------------- recolha

def registar_leituras(lojas: list[dict], agora: datetime) -> None:
    """Só para auditoria: guarda cada leitura (também as de :05, :15...) das máquinas em uso ou concluídas, durante 5 dias.
    Não entra em nenhuma conta."""
    caminho = DATA / f"leituras_recentes{SUFIXO}.csv"
    corte = iso(agora - timedelta(days=5))
    linhas = []
    if caminho.exists():
        with caminho.open(encoding="utf-8", newline="") as f:
            linhas = [l for l in f.read().splitlines()[1:] if l and l[:20] >= corte]
    for lj in lojas:
        if not lj.get("ok"):
            continue
        for m in lj["maquinas"]:
            if m.get("estado") in ("em_uso", "concluido"):
                linhas.append(f"{iso(agora)},{lj['nome']},{m['numero']},{m['tipo']},{m['estado']},{'' if m.get('tempo_restante_min') is None else m['tempo_restante_min']}")
    caminho.write_text("ts,loja,maquina,tipo,estado,resto_min\n" + "\n".join(linhas) + "\n", encoding="utf-8")


def recolher() -> int:
    DATA.mkdir(exist_ok=True)
    agora = agora_utc()
    anterior = carregar_anterior()
    lojas_saida, ciclos_novos, falhas = [], [], 0

    for loja in ler_lojas():
        prev = anterior.get(loja["nome"], {})
        prev_maq = {m["numero"]: m for m in prev.get("maquinas", [])}
        try:
            leituras = obter_leituras(loja, prev_maq, agora)
            ciclos_novos += processar_ciclos(loja, leituras, prev_maq, agora)
            registo = {
                "nome": loja["nome"], "cidade": loja["cidade"], "ok": True, "erro": None,
                "atualizado_em": iso(agora), "maquinas": leituras,
            }
            print(f"[OK] {loja['nome']}: {len(leituras)} máquinas")
        except Exception as exc:  # uma loja a falhar não pára as outras
            falhas += 1
            registo = {
                "nome": loja["nome"], "cidade": loja["cidade"], "ok": False,
                "erro": f"{type(exc).__name__}: {exc}"[:200],
                "atualizado_em": prev.get("atualizado_em"), "maquinas": prev.get("maquinas", []),
            }
            print(f"[FALHOU] {loja['nome']}: {exc}")
        lojas_saida.append(registo)

    escrever_json(LATEST, {"gerado_em": iso(agora), "fonte": FONTE, "lojas": lojas_saida})
    acumular_ocupacao(lojas_saida, agora)
    try:
        registar_leituras(lojas_saida, agora)
    except Exception as exc:  # auditoria: nunca pode estragar a recolha
        print(f"[AVISO] leituras recentes: {exc}")
    migrar_secadoras()
    aplicar_correcoes()
    acrescentar_ciclos(ciclos_novos)
    atualizar_resumo(ciclos_novos)
    print(f"{len(ciclos_novos)} ciclos novos; {falhas} loja(s) com falha.")
    return 1 if lojas_saida and falhas == len(lojas_saida) else 0


# ---------------------------------------------------------------- resumo

def resumo(mes: str | None) -> None:
    mes = mes or datetime.now(FUSO).strftime("%Y-%m")
    contagem: dict[str, list[int]] = {}
    if RESUMO.exists():
        with RESUMO.open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                if r["dia"].startswith(mes):
                    c = contagem.setdefault(r["loja"], [0, 0])
                    c[0] += int(r["lavagens"])
                    c[1] += int(r["secagens"])
    if not contagem:
        print(f"Sem ciclos registados em {mes}.")
        return
    print(f"Atividade em {mes} ({'DADOS SIMULADOS' if FONTE == 'simulada' else 'dados reais'})")
    print(f"{'Loja':32} {'Lavagens':>9} {'Secagens':>9} {'Total':>7}")
    tl = ts = 0
    for loja in sorted(contagem):
        l, s = contagem[loja]
        tl, ts = tl + l, ts + s
        print(f"{loja:32} {l:9} {s:9} {l + s:7}")
    print(f"{'Total da rede':32} {tl:9} {ts:9} {tl + ts:7}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--resumo":
        resumo(sys.argv[2] if len(sys.argv) > 2 else None)
    else:
        sys.exit(recolher())
