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

FONTE = "simulada": os números são inventados (mas coerentes entre leituras),
para testar tudo o resto. Quando tiveres o pedido real da app, implementa
fetch_location_status() e muda FONTE para "speedqueen". Os ficheiros simulados
têm "_simulado" no nome, por isso não contaminam as estatísticas reais.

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
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

FONTE = "simulada"  # trocar para "speedqueen" quando fetch_location_status() for real
INTERVALO_MIN = 10

RAIZ = Path(__file__).resolve().parent
LOJAS_CSV = RAIZ / "stores.csv"
DATA = RAIZ / "data"
LATEST = DATA / "latest.json"
SUFIXO = "_simulado" if FONTE == "simulada" else ""
RESUMO = DATA / f"resumo_diario{SUFIXO}.csv"
CAMPOS_RESUMO = ["dia", "loja", "lavagens", "secagens"]
CAMPOS_CICLOS = ["loja", "cidade", "maquina", "tipo", "iniciado_em", "concluido_em", "duracao_min"]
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

def fetch_location_status(pin: str) -> list[dict]:
    """SUBSTITUIR pelo pedido real da app Speed Queen.

    Deve devolver uma lista com uma entrada por máquina:
        {"numero": "W1", "tipo": "lavadora" | "secadora",
         "estado": "disponivel" | "em_uso" | "concluido" | "fora_servico" | "desconhecido",
         "tempo_restante_min": int | None}
    """
    raise NotImplementedError("Falta ligar ao pedido real da app (ver README).")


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

def processar_ciclos(loja: dict, leituras: list[dict], anteriores: dict, agora: datetime) -> list[dict]:
    """Abre/fecha ciclos comparando cada máquina com a leitura anterior."""
    novos = []
    for m in leituras:
        aberto = anteriores.get(m["numero"], {}).get("ciclo_iniciado_em")
        estado = m["estado"]
        if estado == "em_uso":
            m["ciclo_iniciado_em"] = aberto or iso(agora)
        elif estado in ("disponivel", "concluido"):
            if aberto:
                minutos = round((agora - parse(aberto)).total_seconds() / 60)
                novos.append(
                    {
                        "loja": loja["nome"],
                        "cidade": loja["cidade"],
                        "maquina": m["numero"],
                        "tipo": m["tipo"],
                        "iniciado_em": aberto,
                        "concluido_em": iso(agora),
                        "duracao_min": minutos,
                    }
                )
            m["ciclo_iniciado_em"] = None
        elif estado == "fora_servico":
            m["ciclo_iniciado_em"] = None  # ciclo interrompido: não conta
        else:  # desconhecido: mantém o que havia
            m["ciclo_iniciado_em"] = aberto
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


def acrescentar_ciclos(novos: list[dict]) -> None:
    """Um ficheiro por mês (ciclos-AAAA-MM.csv), só para consulta e auditoria."""
    por_mes: dict[str, list[dict]] = {}
    for c in novos:
        por_mes.setdefault(dia_local(c["concluido_em"])[:7], []).append(c)
    for mes, linhas in por_mes.items():
        caminho = DATA / f"ciclos{SUFIXO}-{mes}.csv"
        existe = caminho.exists() and caminho.stat().st_size > 0
        with caminho.open("a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CAMPOS_CICLOS, lineterminator="\n")
            if not existe:
                w.writeheader()
            w.writerows(linhas)


def atualizar_resumo(novos: list[dict]) -> None:
    """Resumo diário por loja: é pequeno e é o que o dashboard descarrega."""
    tabela: dict[tuple[str, str], list[int]] = {}
    if RESUMO.exists():
        with RESUMO.open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                tabela[(r["dia"], r["loja"])] = [int(r["lavagens"]), int(r["secagens"])]
    for c in novos:
        linha = tabela.setdefault((dia_local(c["concluido_em"]), c["loja"]), [0, 0])
        linha[0 if c["tipo"] == "lavadora" else 1] += 1
    if not novos and RESUMO.exists():
        return
    tmp = RESUMO.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(CAMPOS_RESUMO)
        for (dia, loja), (lav, sec) in sorted(tabela.items()):
            w.writerow([dia, loja, lav, sec])
    tmp.replace(RESUMO)


# ---------------------------------------------------------------- recolha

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
