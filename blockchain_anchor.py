#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GigaVeritas Digital Evidence Framework - Blockchain Anchor (OpenTimestamps)
Project: GigaVeritas-Digital-Evidence-Framework | IceVeritas
Author: Atanas Atanasov
Version: 1.1.0
Marco técnico:
OpenTimestamps Protocol - Cryptographic Timestamping.
Bitcoin Blockchain - Public timestamp anchoring.

Compatibilidad : Python 3.9+ (biblioteca estándar; Windows / Linux)

Descripción:
Realiza el anclaje criptográfico de una raíz Merkle (SHA-256) mediante
el protocolo OpenTimestamps y calendarios públicos distribuidos.
Ancla criptográficamente la raíz de Merkle (SHA-256) en calendarios públicos de
OpenTimestamps sin dependencias externas (solo librería estándar de Python).
Subcomandos:
  - stamp   : Envía la merkle_root a calendarios OTS y genera .ots + JSON.
  - upgrade : Consulta los calendarios pendientes para completar la prueba de bloque Bitcoin.
  - inspect : Analiza un recibo .ots y muestra bloques Bitcoin confirmados o calendarios pendientes.
"""

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

PROGRAM_VERSION = "Blockchain Anchor V1.1.0"
SCHEMA_STAMP = "iceveritas.blockchain_anchor.v1"
SCHEMA_UPGRADE = "iceveritas.blockchain_upgrade.v1"

# Cabecera mágica estándar del protocolo OpenTimestamps v1
OTS_HEADER_MAGIC = b"\x00OpenTimestamps\x00\x00Proof\x00\xbf\x89\xe2\xe8\x84\xe8\x92\x94"
OTS_MAJOR_VERSION = b"\x01"
OTS_TAG_FORK = 0xFF
OTS_TAG_ATTESTATION = 0x00

# Etiquetas de atestación de 8 bytes (OpenTimestamps v1)
ATTESTATION_PENDING = bytes.fromhex("83dfe30d2ef90c8e")
ATTESTATION_BITCOIN = bytes.fromhex("0588960d73d71901")
ATTESTATION_LITECOIN = bytes.fromhex("06869a0d73d71901")
ATTESTATION_ETHEREUM = bytes.fromhex("30fe8087b5c7ea0d")

# Operaciones unarias (1 byte)
UNARY_OPS = {
    0x02: ("SHA1", lambda d: hashlib.sha1(d).digest()),
    0x03: ("RIPEMD160", lambda d: hashlib.new("ripemd160", d).digest()),
    0x08: ("SHA256", lambda d: hashlib.sha256(d).digest()),
    0x67: ("KECCAK256", None),
    0xF2: ("REVERSE", lambda d: d[::-1]),
    0xF3: ("HEXLIFY", lambda d: d.hex().encode("ascii")),
}

# Operaciones binarias con payload varbytes (1 byte + varbytes)
BINARY_OPS = {
    0xF0: ("APPEND", lambda d, arg: d + arg),
    0xF1: ("PREPEND", lambda d, arg: arg + d),
}

DEFAULT_CALENDARS = [
    "https://alice.btc.calendar.opentimestamps.org",
    "https://bob.btc.calendar.opentimestamps.org",
    "https://finney.calendar.eternitywall.com",
    "https://ots.btc.catallaxy.com",
]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(filepath: Path) -> str:
    h = hashlib.sha256()
    with filepath.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Serialización / Deserialización de primitivas OpenTimestamps (varuint/varbytes)
# ---------------------------------------------------------------------------

class OTSStream:
    def __init__(self, data: bytes, pos: int = 0):
        self.data = data
        self.pos = pos

    def read_bytes(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise EOFError("Fin inesperado del flujo binario OTS.")
        out = self.data[self.pos : self.pos + n]
        self.pos += n
        return out

    def read_byte(self) -> int:
        return self.read_bytes(1)[0]

    def read_varuint(self) -> int:
        value = 0
        shift = 0
        while True:
            b = self.read_byte()
            value |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        return value

    def read_varbytes(self) -> bytes:
        length = self.read_varuint()
        return self.read_bytes(length)


def encode_varuint(value: int) -> bytes:
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def encode_varbytes(payload: bytes) -> bytes:
    return encode_varuint(len(payload)) + payload


# ---------------------------------------------------------------------------
# Parser y transformador del árbol de marcas de tiempo (Timestamp Tree)
# ---------------------------------------------------------------------------

def parse_timestamp_node(stream: OTSStream, current_digest: bytes) -> dict:
    """Parsea recursivamente un nodo del árbol OpenTimestamps a partir de current_digest."""
    branches = []
    while True:
        tag = stream.read_byte()
        if tag == OTS_TAG_FORK:
            branches.append(parse_branch(stream, current_digest))
        else:
            branches.append(parse_branch_from_tag(tag, stream, current_digest))
            break
    return {"digest": current_digest, "branches": branches}


def parse_branch(stream: OTSStream, current_digest: bytes) -> dict:
    tag = stream.read_byte()
    return parse_branch_from_tag(tag, stream, current_digest)


def parse_branch_from_tag(tag: int, stream: OTSStream, current_digest: bytes) -> dict:
    if tag == OTS_TAG_ATTESTATION:
        att_type = stream.read_bytes(8)
        payload = stream.read_varbytes()
        info = {"type": "attestation", "att_type": att_type, "payload": payload, "digest": current_digest}
        if att_type == ATTESTATION_PENDING:
            p_stream = OTSStream(payload)
            uri = p_stream.read_varbytes().decode("utf-8", errors="replace")
            info["kind"] = "pending"
            info["calendar_uri"] = uri
        elif att_type == ATTESTATION_BITCOIN:
            p_stream = OTSStream(payload)
            height = p_stream.read_varuint()
            info["kind"] = "bitcoin"
            info["block_height"] = height
        else:
            info["kind"] = f"unknown_{att_type.hex()}"
        return info

    if tag in UNARY_OPS:
        op_name, fn = UNARY_OPS[tag]
        next_digest = fn(current_digest) if fn else current_digest
        child = parse_timestamp_node(stream, next_digest)
        return {"type": "op", "tag": tag, "op_name": op_name, "arg": None, "child": child}

    if tag in BINARY_OPS:
        op_name, fn = BINARY_OPS[tag]
        arg = stream.read_varbytes()
        next_digest = fn(current_digest, arg)
        child = parse_timestamp_node(stream, next_digest)
        return {"type": "op", "tag": tag, "op_name": op_name, "arg": arg, "child": child}

    raise ValueError(f"Etiqueta de operación OTS desconocida: 0x{tag:02x}")


def serialize_timestamp_node(node: dict) -> bytes:
    """Serializa de nuevo un nodo del árbol OTS en formato binario estándar."""
    branches = node["branches"]
    buf = bytearray()
    for idx, br in enumerate(branches):
        if idx < len(branches) - 1:
            buf.append(OTS_TAG_FORK)
        buf.extend(serialize_branch(br))
    return bytes(buf)


def serialize_branch(br: dict) -> bytes:
    if br["type"] == "attestation":
        return bytes([OTS_TAG_ATTESTATION]) + br["att_type"] + encode_varbytes(br["payload"])
    if br["type"] == "raw_tail":
        return br["raw_bytes"]
    if br["type"] == "op":
        buf = bytearray([br["tag"]])
        if br["arg"] is not None:
            buf.extend(encode_varbytes(br["arg"]))
        buf.extend(serialize_timestamp_node(br["child"]))
        return bytes(buf)
    raise ValueError(f"Nodo desconocido al serializar: {br['type']}")


def collect_attestations(node: dict, out: list[dict]) -> None:
    for br in node["branches"]:
        if br["type"] == "attestation":
            out.append(br)
        elif br["type"] == "op":
            collect_attestations(br["child"], out)


# ---------------------------------------------------------------------------
# Comunicación HTTP con calendarios OpenTimestamps
# ---------------------------------------------------------------------------

def submit_to_calendar(calendar_url: str, digest_bytes: bytes, timeout: int = 15) -> bytes:
    endpoint = f"{calendar_url.rstrip('/')}/digest"
    req = urllib.request.Request(
        endpoint,
        data=digest_bytes,
        method="POST",
        headers={
            "Accept": "application/vnd.opentimestamps.v1",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "GigaVeritas-BlockchainAnchor/1.1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} desde {endpoint}")
        return resp.read()


def fetch_upgraded_timestamp(calendar_url: str, commitment_bytes: bytes, timeout: int = 15) -> bytes:
    endpoint = f"{calendar_url.rstrip('/')}/timestamp/{commitment_bytes.hex()}"
    req = urllib.request.Request(
        endpoint,
        method="GET",
        headers={
            "Accept": "application/vnd.opentimestamps.v1",
            "User-Agent": "GigaVeritas-BlockchainAnchor/1.1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} desde {endpoint}")
        return resp.read()


def build_ots_proof(digest_bytes: bytes, calendar_responses: list[bytes]) -> bytes:
    if not calendar_responses:
        raise ValueError("Se requiere al menos una respuesta de calendario válida.")

    buf = bytearray()
    buf.extend(OTS_HEADER_MAGIC)
    buf.extend(OTS_MAJOR_VERSION)
    buf.append(0x08)  # SHA256
    buf.extend(digest_bytes)

    total = len(calendar_responses)
    for idx, cal_proof in enumerate(calendar_responses):
        if idx < total - 1:
            buf.append(OTS_TAG_FORK)
        buf.extend(cal_proof)

    return bytes(buf)


# ---------------------------------------------------------------------------
# Comandos CLI: stamp / upgrade / inspect
# ---------------------------------------------------------------------------

def cmd_stamp(args: argparse.Namespace) -> int:
    bundle_path = Path(args.bundle).resolve()
    if not bundle_path.is_file():
        print(f"[ERROR] No existe el archivo bundle de Merkle: {bundle_path}", file=sys.stderr)
        return 1

    bundle_sha256 = sha256_file(bundle_path)
    with bundle_path.open("r", encoding="utf-8") as f:
        bundle_data = json.load(f)

    if bundle_data.get("schema") != "iceveritas.merkle_tree.v1":
        print(f"[ERROR] Esquema no soportado en bundle: {bundle_data.get('schema')}", file=sys.stderr)
        return 1

    merkle_root_hex = bundle_data["merkle_root"].strip().lower()
    if len(merkle_root_hex) != 64:
        print(f"[ERROR] merkle_root inválida: {merkle_root_hex}", file=sys.stderr)
        return 1

    digest_bytes = bytes.fromhex(merkle_root_hex)
    source_manifest = bundle_data.get("source_manifest", {})
    audit_id = source_manifest.get("audit_id", "UNKNOWN-AUDIT")

    out_dir = Path(args.output_dir).resolve() if args.output_dir else bundle_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    calendars = args.calendar if args.calendar else DEFAULT_CALENDARS
    calendar_results = []
    valid_proof_blobs = []

    print(f"[*] Anclando Merkle Root: {merkle_root_hex}")
    print(f"[*] Audit ID: {audit_id} | Hojas comprometidas: {bundle_data.get('leaf_count')}")

    for cal_url in calendars:
        try:
            blob = submit_to_calendar(cal_url, digest_bytes, timeout=args.timeout)
            valid_proof_blobs.append(blob)
            calendar_results.append({
                "calendar_url": cal_url,
                "status": "accepted",
                "response_bytes": len(blob),
                "response_sha256": sha256_bytes(blob),
                "error": None,
            })
            print(f"    [OK] {cal_url} ({len(blob)} bytes recibidos)")
        except Exception as exc:
            calendar_results.append({
                "calendar_url": cal_url,
                "status": "failed",
                "response_bytes": 0,
                "response_sha256": None,
                "error": str(exc),
            })
            print(f"    [WARN] {cal_url} -> {exc}", file=sys.stderr)

    if len(valid_proof_blobs) < args.min_calendars:
        print(
            f"[ERROR] Solo respondieron {len(valid_proof_blobs)} calendarios "
            f"(mínimo requerido: {args.min_calendars}).",
            file=sys.stderr,
        )
        return 2

    ts_compact = utc_now_compact()
    ts_iso = utc_now_iso()
    run_id = str(uuid.uuid4())

    ots_bytes = build_ots_proof(digest_bytes, valid_proof_blobs)
    ots_filename = f"merkle_root_{audit_id}_{ts_compact}.ots"
    ots_path = out_dir / ots_filename
    ots_path.write_bytes(ots_bytes)
    ots_sha256 = sha256_bytes(ots_bytes)

    root_txt_filename = f"merkle_root_{audit_id}_{ts_compact}.sha256"
    root_txt_path = out_dir / root_txt_filename
    root_txt_path.write_text(f"{merkle_root_hex}  {bundle_path.name}\n", encoding="utf-8")

    anchor_record = {
        "schema": SCHEMA_STAMP,
        "project": "GigaVeritas-Digital-Evidence-Framework",
        "brand": "IceVeritas",
        "author": "Atanas Bozhidarov Atanasov",
        "program_version": PROGRAM_VERSION,
        "generated_utc": ts_iso,
        "run_id": run_id,
        "target_merkle_bundle": {
            "filename": bundle_path.name,
            "bundle_sha256": bundle_sha256,
            "merkle_root": merkle_root_hex,
            "leaf_count": bundle_data.get("leaf_count"),
            "tree_depth": bundle_data.get("tree_depth"),
            "audit_id": audit_id,
            "manifest_filename": source_manifest.get("filename"),
            "manifest_sha256": source_manifest.get("manifest_sha256"),
        },
        "opentimestamps": {
            "protocol_version": 1,
            "target_hash_algorithm": "SHA-256",
            "status": "pending_bitcoin_confirmation",
            "ots_receipt_file": ots_filename,
            "ots_receipt_sha256": ots_sha256,
            "ots_receipt_size_bytes": len(ots_bytes),
            "root_digest_file": root_txt_filename,
            "calendars_accepted": len(valid_proof_blobs),
            "calendars_queried": len(calendars),
            "calendars": calendar_results,
        },
    }

    anchor_json_filename = f"blockchain_anchor_{audit_id}_{ts_compact}.json"
    anchor_json_path = out_dir / anchor_json_filename
    anchor_json_path.write_text(
        json.dumps(anchor_record, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    print(f"\n[SUCCESS] Sello OpenTimestamps generado:")
    print(f"  - Recibo binario OTS : {ots_path} (SHA-256: {ots_sha256})")
    print(f"  - Acta JSON          : {anchor_json_path}")
    print(f"  - Calendarios OK     : {len(valid_proof_blobs)}/{len(calendars)}")
    return 0


def upgrade_node_recursive(node: dict, timeout: int, report: list[dict]) -> int:
    """Recorre el árbol OTS y sustituye atestaciones pendientes confirmadas por Bitcoin."""
    upgraded_count = 0
    new_branches = []

    for br in node["branches"]:
        if br["type"] == "attestation" and br.get("kind") == "pending":
            cal_uri = br["calendar_uri"]
            commitment = br["digest"]
            try:
                tail_bytes = fetch_upgraded_timestamp(cal_uri, commitment, timeout=timeout)
                # Parseamos la respuesta del calendario para verificar que contiene bloque Bitcoin
                sub_stream = OTSStream(tail_bytes)
                sub_tree = parse_timestamp_node(sub_stream, commitment)
                sub_atts = []
                collect_attestations(sub_tree, sub_atts)
                btc_blocks = [a["block_height"] for a in sub_atts if a.get("kind") == "bitcoin"]

                if btc_blocks:
                    # Reemplazamos la rama pendiente con las ramas confirmadas devueltas
                    for sub_br in sub_tree["branches"]:
                        new_branches.append(sub_br)
                    upgraded_count += 1
                    report.append({
                        "calendar_url": cal_uri,
                        "commitment_hex": commitment.hex(),
                        "status": "upgraded_to_bitcoin",
                        "bitcoin_block_heights": btc_blocks,
                        "error": None,
                    })
                    print(f"    [UPGRADED] {cal_uri} -> Confirmado en bloque Bitcoin #{btc_blocks[0]}")
                else:
                    new_branches.append(br)
                    report.append({
                        "calendar_url": cal_uri,
                        "commitment_hex": commitment.hex(),
                        "status": "still_pending",
                        "bitcoin_block_heights": [],
                        "error": "El calendario respondió pero aún no incluye cabecera de bloque Bitcoin.",
                    })
                    print(f"    [PENDING]  {cal_uri} -> Aún esperando minado de bloque")
            except urllib.error.HTTPError as http_err:
                new_branches.append(br)
                msg = f"HTTP {http_err.code} (bloque aún pendiente de confirmación)" if http_err.code == 404 else str(http_err)
                report.append({
                    "calendar_url": cal_uri,
                    "commitment_hex": commitment.hex(),
                    "status": "still_pending",
                    "bitcoin_block_heights": [],
                    "error": msg,
                })
                print(f"    [PENDING]  {cal_uri} -> {msg}")
            except Exception as exc:
                new_branches.append(br)
                report.append({
                    "calendar_url": cal_uri,
                    "commitment_hex": commitment.hex(),
                    "status": "error",
                    "bitcoin_block_heights": [],
                    "error": str(exc),
                })
                print(f"    [WARN]     {cal_uri} -> {exc}", file=sys.stderr)
        elif br["type"] == "op":
            upgraded_count += upgrade_node_recursive(br["child"], timeout, report)
            new_branches.append(br)
        else:
            new_branches.append(br)

    node["branches"] = new_branches
    return upgraded_count


def cmd_upgrade(args: argparse.Namespace) -> int:
    ots_path = Path(args.ots).resolve()
    if not ots_path.is_file():
        print(f"[ERROR] No existe el archivo .ots: {ots_path}", file=sys.stderr)
        return 1

    raw = ots_path.read_bytes()
    if not raw.startswith(OTS_HEADER_MAGIC):
        print("[ERROR] Cabecera mágica OpenTimestamps no válida.", file=sys.stderr)
        return 2

    stream = OTSStream(raw, pos=len(OTS_HEADER_MAGIC))
    version = stream.read_byte()
    op_hash = stream.read_byte()
    if version != 1 or op_hash != 0x08:
        print(f"[ERROR] Versión ({version}) u operación hash (0x{op_hash:02x}) no soportada.", file=sys.stderr)
        return 2

    root_digest = stream.read_bytes(32)
    tree = parse_timestamp_node(stream, root_digest)

    initial_atts = []
    collect_attestations(tree, initial_atts)
    already_btc = [a["block_height"] for a in initial_atts if a.get("kind") == "bitcoin"]
    pending_list = [a for a in initial_atts if a.get("kind") == "pending"]

    print(f"[*] Inspeccionando recibo: {ots_path.name}")
    print(f"[*] Merkle Root comprometida: {root_digest.hex()}")
    print(f"[*] Atestaciones Bitcoin existentes: {len(already_btc)} | Pendientes: {len(pending_list)}")

    if not pending_list:
        print("[INFO] No quedan atestaciones pendientes; el archivo .ots ya está completamente confirmado.")
        return 0

    report = []
    upgraded_count = upgrade_node_recursive(tree, timeout=args.timeout, report=report)

    if upgraded_count == 0:
        print("\n[INFO] Ningún calendario ha confirmado aún el bloque de Bitcoin. Vuelve a ejecutar 'upgrade' en 30-60 minutos.")
        return 3

    out_dir = Path(args.output_dir).resolve() if args.output_dir else ots_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    ts_compact = utc_now_compact()
    ts_iso = utc_now_iso()

    upgraded_bytes = (
        OTS_HEADER_MAGIC
        + bytes([version, op_hash])
        + root_digest
        + serialize_timestamp_node(tree)
    )

    final_atts = []
    collect_attestations(tree, final_atts)
    confirmed_blocks = sorted({a["block_height"] for a in final_atts if a.get("kind") == "bitcoin"})
    remaining_pending = sum(1 for a in final_atts if a.get("kind") == "pending")

    upgraded_filename = f"{ots_path.stem}_upgraded_{ts_compact}.ots"
    upgraded_path = out_dir / upgraded_filename
    upgraded_path.write_bytes(upgraded_bytes)
    upgraded_sha256 = sha256_bytes(upgraded_bytes)

    upgrade_record = {
        "schema": SCHEMA_UPGRADE,
        "project": "GigaVeritas-Digital-Evidence-Framework",
        "brand": "IceVeritas",
        "author": "Atanas Bozhidarov Atanasov",
        "program_version": PROGRAM_VERSION,
        "upgraded_utc": ts_iso,
        "run_id": str(uuid.uuid4()),
        "source_ots": {
            "filename": ots_path.name,
            "sha256": sha256_bytes(raw),
            "size_bytes": len(raw),
        },
        "upgraded_ots": {
            "filename": upgraded_filename,
            "sha256": upgraded_sha256,
            "size_bytes": len(upgraded_bytes),
            "merkle_root": root_digest.hex(),
            "status": "confirmed_in_bitcoin" if confirmed_blocks else "pending",
            "confirmed_bitcoin_blocks": confirmed_blocks,
            "calendars_upgraded_now": upgraded_count,
            "pending_attestations_remaining": remaining_pending,
        },
        "calendar_checks": report,
    }

    upgrade_json_filename = f"blockchain_upgrade_{ots_path.stem}_{ts_compact}.json"
    upgrade_json_path = out_dir / upgrade_json_filename
    upgrade_json_path.write_text(
        json.dumps(upgrade_record, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    print(f"\n[SUCCESS] Recibo .ots actualizado con prueba de bloque Bitcoin:")
    print(f"  - Nuevo archivo .ots   : {upgraded_path} (SHA-256: {upgraded_sha256})")
    print(f"  - Acta JSON upgrade    : {upgrade_json_path}")
    print(f"  - Bloques Bitcoin      : {confirmed_blocks}")
    print(f"  - Pendientes restantes : {remaining_pending}")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    ots_path = Path(args.ots).resolve()
    if not ots_path.is_file():
        print(f"[ERROR] No existe el archivo .ots: {ots_path}", file=sys.stderr)
        return 1

    raw = ots_path.read_bytes()
    if not raw.startswith(OTS_HEADER_MAGIC):
        print("[INVALID] Cabecera mágica OpenTimestamps no válida.", file=sys.stderr)
        return 2

    stream = OTSStream(raw, pos=len(OTS_HEADER_MAGIC))
    version = stream.read_byte()
    op_hash = stream.read_byte()
    digest = stream.read_bytes(32).hex()

    print(f"[VALID OTS HEADER] Versión protocolo: {version} | Hash op: 0x{op_hash:02x}")
    print(f"  - Digest comprometido (Merkle Root): {digest}")
    print(f"  - Tamaño total del recibo          : {len(raw)} bytes")
    print(f"  - SHA-256 del archivo .ots         : {sha256_bytes(raw)}")

    try:
        tree = parse_timestamp_node(stream, bytes.fromhex(digest))
        atts = []
        collect_attestations(tree, atts)
        btc = [a["block_height"] for a in atts if a.get("kind") == "bitcoin"]
        pend = [a["calendar_uri"] for a in atts if a.get("kind") == "pending"]
        print(f"  - Atestaciones Bitcoin confirmadas : {btc if btc else 'Ninguna (aún pendiente)'}")
        print(f"  - Atestaciones pendientes          : {len(pend)}")
        for uri in pend:
            print(f"      * {uri}")
    except Exception as exc:
        print(f"  [WARN] No se pudo detallar el árbol interno: {exc}")

    if args.expected_root:
        expected = args.expected_root.strip().lower()
        if digest == expected:
            print("[MATCH] El digest del .ots coincide exactamente con la raíz esperada.")
            return 0
        else:
            print(f"[MISMATCH] Esperado: {expected} | Encontrado: {digest}", file=sys.stderr)
            return 3
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="GigaVeritas Blockchain Anchor - Sellado y actualización OpenTimestamps (.ots)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_stamp = sub.add_parser("stamp", help="Envía la merkle_root a calendarios OpenTimestamps y genera .ots + JSON.")
    p_stamp.add_argument("--bundle", required=True, help="Ruta al JSON generado por merkle_tree.py")
    p_stamp.add_argument("--output-dir", default=None, help="Directorio de salida (por defecto el mismo del bundle)")
    p_stamp.add_argument("--calendar", action="append", default=None, help="URL de calendario OTS personalizado (repetible)")
    p_stamp.add_argument("--min-calendars", type=int, default=2, help="Mínimo de calendarios aceptados (defecto: 2)")
    p_stamp.add_argument("--timeout", type=int, default=15, help="Timeout HTTP en segundos (defecto: 15)")
    p_stamp.set_defaults(func=cmd_stamp)

    p_upg = sub.add_parser("upgrade", help="Actualiza un recibo .ots pendiente con la confirmación de bloque Bitcoin.")
    p_upg.add_argument("--ots", required=True, help="Ruta al archivo .ots generado por stamp")
    p_upg.add_argument("--output-dir", default=None, help="Directorio de salida (por defecto el mismo del .ots)")
    p_upg.add_argument("--timeout", type=int, default=15, help="Timeout HTTP en segundos (defecto: 15)")
    p_upg.set_defaults(func=cmd_upgrade)

    p_insp = sub.add_parser("inspect", help="Inspecciona un recibo .ots, bloques confirmados y raíz comprometida.")
    p_insp.add_argument("--ots", required=True, help="Ruta al archivo .ots")
    p_insp.add_argument("--expected-root", default=None, help="Merkle root hexadecimal esperada para cotejo")
    p_insp.set_defaults(func=cmd_inspect)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())