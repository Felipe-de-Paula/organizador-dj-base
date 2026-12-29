#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Consolidador automático da Base Comunitária Anônima de BPM.

Fluxo em duas fases (à prova de falhas, zero PAT):
1. Modo padrão (`--arquivo base_comunitaria_bpm.json --saida-buckets buckets.json`):
   - Consulta `GET /consolidar` no Worker Cloudflare autenticado por `CURADOR_KEY`.
   - Revalida todos os itens contra o firewall de privacidade (zero nomes de arquivo,
     caminhos de disco ou sufixos pessoais).
   - Incorpora novas faixas e exemplos com consenso (>= 2 DJs) em `base_comunitaria_bpm.json`
     sem sobrescrever registros já existentes.
   - Grava o manifesto dos buckets processados para confirmação pós-push.
2. Modo confirmação (`--confirmar buckets.json`):
   - Chamado SOMENTE após `git push` bem-sucedido no GitHub Actions.
   - Envia `POST /consolidar` (`{"acao": "confirmar", ...}`) para limpar do `BPM_KV`
     os buckets já publicados na base pública.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

MAX_EXEMPLOS = 5000

RELACOES_VALIDAS = {
    "principal",
    "metade",
    "dobro",
    "tres_quartos",
    "quatro_tercos",
    "tres_meios",
    "dois_tercos",
}

CAMPOS_PROIBIDOS = {
    "arquivo",
    "caminho",
    "origem_path",
    "pasta_origem",
    "pasta_destino",
    "nome_original",
}

_RE_LIMPAR_CHAVE = re.compile(
    r"\b(?:dj\s+carlinhos|club\s+edit|x\s+tended|extended|radio\s+mix|repost|remix|rmx|edit|version|clean|dirty)\b",
    re.IGNORECASE,
)
_RE_NAO_ALNUM = re.compile(r"[^a-z0-9]+")


def arredondar_metade_para_cima(valor: float) -> int:
    return int(math.floor(float(valor) + 0.5))


def sanitizar_chave(ch: str) -> str:
    partes = str(ch or "").lower().split("|", 1)
    limpas = []
    for pt in partes:
        s = _RE_LIMPAR_CHAVE.sub(" ", pt)
        s = _RE_NAO_ALNUM.sub(" ", s).strip()
        limpas.append(s)
    if len(limpas) == 2 and limpas[0] and limpas[1]:
        return f"{limpas[0]}|{limpas[1]}"[:120]
    return (limpas[-1] if limpas else "")[:120]


def sanitizar_estilo(estilo: str) -> str:
    s = _RE_LIMPAR_CHAVE.sub(" ", str(estilo or "").lower())
    s = _RE_NAO_ALNUM.sub(" ", s).strip()
    return s[:64]


def id_anonimo_exemplo(ch: str, bpm_p: float, bpm_e: float, rel: str) -> str:
    bruto = f"{ch}|{round(bpm_p, 1)}|{round(bpm_e, 1)}|{rel}".encode("utf-8")
    return "anon_" + hashlib.sha256(bruto).hexdigest()[:14]


def contem_campo_proibido(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return True
    return any(k in CAMPOS_PROIBIDOS for k in obj.keys())


def requisicao_worker(
    url: str,
    curador_key: str,
    metodo: str = "GET",
    payload: Dict[str, Any] | None = None,
    timeout: int = 25,
) -> Dict[str, Any]:
    headers = {
        "X-Curador-Key": curador_key,
        "Accept": "application/json",
        "User-Agent": "OrganizadorDJ-Consolidator/1.0",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data, headers=headers, method=metodo)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        corpo = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Erro HTTP {exc.code} ao chamar coletor: {corpo}") from exc


def mesclar_pendentes_na_base(
    base: Dict[str, Any],
    pendentes_faixas: Dict[str, Any],
    pendentes_exemplos: Dict[str, Any],
) -> Tuple[int, int, List[str], List[str]]:
    mems = base.setdefault("memoria_faixas", {})
    exs = base.setdefault("exemplos", [])
    if not isinstance(mems, dict):
        mems = {}
        base["memoria_faixas"] = mems
    if not isinstance(exs, list):
        exs = []
        base["exemplos"] = exs

    novas_faixas = 0
    buckets_faixas: List[str] = []

    for bucket, reg in (pendentes_faixas or {}).items():
        if not isinstance(reg, dict):
            continue
        dado = reg.get("dado")
        if contem_campo_proibido(dado):
            continue
        ch = sanitizar_chave(str(dado.get("chave_faixa") or ""))
        rel = str(dado.get("relacao_escolhida") or "")
        try:
            bpm_v = float(dado.get("bpm_validado"))
            bpm_i = int(dado.get("bpm_int"))
        except (TypeError, ValueError):
            continue
        if len(ch) < 5 or rel not in RELACOES_VALIDAS:
            continue
        if not (40.0 <= bpm_v <= 220.0) or not (40 <= bpm_i <= 220):
            continue

        buckets_faixas.append(str(bucket))
        if ch not in mems:
            mems[ch] = {
                "bpm_validado": round(bpm_v, 2),
                "bpm_int": bpm_i,
                "relacao_escolhida": rel,
                "votos": max(1, int(reg.get("votos") or 1)),
                "atualizado_em": str(reg.get("atualizado_em") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")),
            }
            novas_faixas += 1

    ids_existentes = {str(e.get("anon_id") or "") for e in exs if isinstance(e, dict)}
    novos_exemplos = 0
    buckets_exemplos: List[str] = []

    for bucket, reg in (pendentes_exemplos or {}).items():
        if not isinstance(reg, dict):
            continue
        dado = reg.get("dado")
        if contem_campo_proibido(dado):
            continue
        ch = sanitizar_chave(str(dado.get("chave_faixa") or ""))
        rel = str(dado.get("relacao_escolhida") or "")
        try:
            bpm_p = float(dado.get("bpm_principal"))
            bpm_e = float(dado.get("bpm_escolhido"))
            bpm_ei = int(dado.get("bpm_escolhido_int") or arredondar_metade_para_cima(bpm_e))
        except (TypeError, ValueError):
            continue
        if len(ch) < 5 or rel not in RELACOES_VALIDAS:
            continue
        if not (40.0 <= bpm_p <= 220.0) or not (40.0 <= bpm_e <= 220.0) or not (40 <= bpm_ei <= 220):
            continue

        buckets_exemplos.append(str(bucket))
        aid = id_anonimo_exemplo(ch, bpm_p, bpm_e, rel)
        if aid not in ids_existentes:
            decada = re.sub(r"[^0-9s]", "", str(dado.get("decada") or ""), flags=re.IGNORECASE)[:10]
            nivel = str(dado.get("nivel_confianca") or "media")
            if nivel not in ("alta", "media", "baixa"):
                nivel = "media"
            tipo_grade = "flexivel" if str(dado.get("tipo_grade")) == "flexivel" else "fixa"
            novo_ex = {
                "anon_id": aid,
                "chave_faixa": ch,
                "pasta_estilo": sanitizar_estilo(str(dado.get("pasta_estilo") or "")),
                "decada": decada,
                "bpm_principal": round(bpm_p, 2),
                "bpm_escolhido": round(bpm_e, 2),
                "bpm_escolhido_int": bpm_ei,
                "relacao_escolhida": rel,
                "confianca": round(max(0.0, min(1.0, float(dado.get("confianca") or 0.0))), 3),
                "nivel_confianca": nivel,
                "precisa_revisao": bool(dado.get("precisa_revisao", True)),
                "tipo_grade": tipo_grade,
                "score_principal": round(float(dado.get("score_principal") or 0.0), 4),
                "score_metade": round(float(dado.get("score_metade") or 0.0), 4),
                "score_dobro": round(float(dado.get("score_dobro") or 0.0), 4),
                "score_quatro_tercos": round(float(dado.get("score_quatro_tercos") or 0.0), 4),
                "score_tres_quartos": round(float(dado.get("score_tres_quartos") or 0.0), 4),
                "margem_oitava": round(float(dado.get("margem_oitava") or 0.0), 4),
                "alerta_extremo": bool(dado.get("alerta_extremo", False)),
                "alerta_ternaria": bool(dado.get("alerta_ternaria", False)),
                "alerta_concorrente": bool(dado.get("alerta_concorrente", False)),
                "alerta_margem_oitava": bool(dado.get("alerta_margem_oitava", False)),
                "data": str(reg.get("atualizado_em") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")),
            }
            exs.append(novo_ex)
            ids_existentes.add(aid)
            novos_exemplos += 1

    if novas_faixas > 0 or novos_exemplos > 0:
        base["memoria_faixas"] = {k: mems[k] for k in sorted(mems.keys())}
        exs.sort(key=lambda x: (str(x.get("data") or ""), str(x.get("anon_id") or "")))
        if len(exs) > MAX_EXEMPLOS:
            base["exemplos"] = exs[-MAX_EXEMPLOS:]
        base["atualizado_em"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    return novas_faixas, novos_exemplos, buckets_faixas, buckets_exemplos


def escrever_github_output(valores: Dict[str, Any]) -> None:
    caminho = os.environ.get("GITHUB_OUTPUT")
    if not caminho:
        return
    with open(caminho, "a", encoding="utf-8") as fh:
        for k, v in valores.items():
            fh.write(f"{k}={v}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Consolida votos comunitários de BPM do Worker para a base pública.")
    parser.add_argument("--arquivo", default="base_comunitaria_bpm.json", help="Caminho da base JSON.")
    parser.add_argument("--saida-buckets", default="", help="Arquivo temporário para salvar buckets a confirmar após git push.")
    parser.add_argument("--confirmar", default="", help="Confirma limpeza no Worker dos buckets listados neste JSON.")
    args = parser.parse_args()

    coletor_url = os.environ.get(
        "COLETOR_URL",
        "https://organizador-dj-coletor.felipe-depaula16.workers.dev",
    ).rstrip("/")
    curador_key = os.environ.get("CURADOR_KEY", "").strip()
    if not curador_key:
        print("ERRO: segredo CURADOR_KEY ausente no ambiente.", file=sys.stderr)
        return 1

    endpoint = f"{coletor_url}/consolidar"

    if args.confirmar:
        p_conf = Path(args.confirmar)
        if not p_conf.exists():
            print("Nenhum arquivo de buckets para confirmar.")
            return 0
        dados_b = json.loads(p_conf.read_text(encoding="utf-8"))
        fb = dados_b.get("faixas_buckets") or []
        eb = dados_b.get("exemplos_buckets") or []
        if not fb and not eb:
            print("Nenhum bucket pendente para confirmar.")
            return 0
        resp = requisicao_worker(
            endpoint,
            curador_key,
            metodo="POST",
            payload={"acao": "confirmar", "faixas_buckets": fb, "exemplos_buckets": eb},
        )
        if not resp.get("ok"):
            print(f"ERRO ao confirmar limpeza no Worker: {resp}", file=sys.stderr)
            return 1
        print(
            f"Confirmacao concluida no BPM_KV: {resp.get('removidas_faixas', 0)} faixa(s) e "
            f"{resp.get('removidas_exemplos', 0)} exemplo(s) limpos da fila."
        )
        return 0

    resp = requisicao_worker(endpoint, curador_key, metodo="GET")
    if not resp.get("ok"):
        print(f"ERRO na resposta do coletor: {resp}", file=sys.stderr)
        return 1

    tot_f = int(resp.get("total_promovidas_faixas") or 0)
    tot_e = int(resp.get("total_promovidas_exemplos") or 0)
    aguardando = int(resp.get("total_aguardando_consenso") or 0)
    print(
        f"Coletor respondeu OK: {tot_f} faixa(s) promovida(s), {tot_e} exemplo(s) promovido(s), "
        f"{aguardando} item(ns) aguardando consenso."
    )

    if tot_f == 0 and tot_e == 0:
        escrever_github_output({
            "alterou": "false",
            "novas_faixas": 0,
            "novos_exemplos": 0,
            "tem_confirmar": "false",
        })
        print("Base comunitaria ja esta atualizada (nenhuma alteracao necessaria).")
        return 0

    p_base = Path(args.arquivo)
    if p_base.exists():
        base = json.loads(p_base.read_text(encoding="utf-8"))
    else:
        base = {
            "versao_schema": 1,
            "tipo": "base_comunitaria_anonima",
            "memoria_faixas": {},
            "exemplos": [],
        }

    novas_f, novos_e, bf, be = mesclar_pendentes_na_base(
        base,
        resp.get("pendentes_faixas") or {},
        resp.get("pendentes_exemplos") or {},
    )

    alterou = (novas_f > 0) or (novos_e > 0)
    if alterou:
        tmp = p_base.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(base, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(p_base)
        print(
            f"Base atualizada: +{novas_f} faixa(s), +{novos_e} exemplo(s) "
            f"(total: {len(base['memoria_faixas'])} faixas, {len(base['exemplos'])} exemplos)."
        )
    else:
        print("Itens promovidos ja existiam na base; marcando apenas limpeza da fila.")

    tem_confirmar = bool(bf or be)
    if args.saida_buckets and tem_confirmar:
        Path(args.saida_buckets).write_text(
            json.dumps({"faixas_buckets": bf, "exemplos_buckets": be}, ensure_ascii=False),
            encoding="utf-8",
        )

    escrever_github_output({
        "alterou": "true" if alterou else "false",
        "novas_faixas": novas_f,
        "novos_exemplos": novos_e,
        "tem_confirmar": "true" if tem_confirmar else "false",
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
