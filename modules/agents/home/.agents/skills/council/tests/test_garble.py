#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "tree-sitter==0.26.1",
#     "tree-sitter-python==0.25.0",
#     "tree-sitter-javascript==0.25.0",
#     "tree-sitter-typescript==0.23.2",
#     "tree-sitter-rust==0.24.2",
#     "tree-sitter-wgsl-bevy==0.1.4",
# ]
# ///
"""Unit and integration tests for scripts/garble.py.

Run: uv run tests/test_garble.py
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent.parent / "scripts"
GARBLE_SCRIPT = SCRIPT_DIR / "garble.py"
sys.path.insert(0, str(SCRIPT_DIR))

import garble

# ---------------------------------------------------------------------------
# Realistic multi-language fixtures (base vs candidate)
# ---------------------------------------------------------------------------

PY_AUTH_INIT = """\"\"\"Auth package marker.\"\"\"
"""

PY_AUTH_LOGIN_BASE = """#!/usr/bin/env python3
\"\"\"Handle credential verification.

Returns normalized tokens for active accounts.
\"\"\"

# Verify incoming user credentials
def verify_login(id: str, account_map: dict[str, str]) -> str:
    \"\"\"Look up an account by id.\"\"\"
    stored = account_map.get(id)
    if stored is None:
        return "missing"
    ordered = sorted([stored, id])
    return f"ok:{len(ordered)}:{stored}"
"""

PY_AUTH_LOGIN_CAND = """#!/usr/bin/env python3
\"\"\"Handle credential verification.

Returns normalized tokens for active accounts.
\"\"\"

# Verify incoming user credentials with prefix check
def verify_login(id: str, account_map: dict[str, str]) -> str:
    \"\"\"Look up an account by id.\"\"\"
    stored = account_map.get(id)
    if stored is None:
        return "missing"
    ordered = sorted([stored, id])
    prefix = "ok:"
    return f"{prefix}{len(ordered)}:{stored}"
"""

PY_APP_CAND = """from auth.login import verify_login


def run_check(account_map: dict[str, str]) -> str:
    \"\"\"Entry helper sharing a string literal with login.\"\"\"
    fallback = "missing"
    result = verify_login("alice", account_map)
    return result or fallback
"""

PY_DELETED_BASE = """# Legacy module removed in candidate
def legacy_cleanup(items: list[str]) -> int:
    return len(items)
"""

TS_INDEX_CAND = """export { formatBadge } from "./badge";
"""

TS_BADGE_BASE = """// Base badge helper
/* Multi-line
   block comment */
export interface BadgeProps {
    label: string;
    count: number;
}

export function formatBadge(props: BadgeProps): string {
    const pattern = /^badge-[0-9]+$/gi;
    console.log("missing", pattern.test(props.label));
    return `badge:${props.label}:${props.count}`;
}
"""

TS_BADGE_CAND = """// Candidate badge helper
/* Multi-line
   block comment */
export interface BadgeProps {
    label: string;
    count: number;
}

export function formatBadge(props: BadgeProps): string {
    const pattern = /^badge-[0-9]+$/gi;
    console.log("missing", pattern.test(props.label));
    return `badge:${props.label}:${props.count + 1}`;
}
"""

TSX_WIDGET_CAND = """import { useState } from "react";
import { readFileSync } from "node:fs";
import { parse } from "@scope/pkg";
import { formatBadge, BadgeProps } from "./badge";

export function StatusWidget(props: BadgeProps) {
    const [active, setActive] = useState(false);
    const title = formatBadge(props);
    void readFileSync;
    void parse;
    return (
        <section>
            <h1>Status Header</h1>
            <button onClick={() => setActive(!active)}>
                {title}
            </button>
        </section>
    );
}
"""

RS_MOD_CAND = """pub mod ledger;
"""

RS_LEDGER_BASE = """//! Ledger storage module.
/// Holds account balances.
/* Block
   comment */
pub struct LedgerEntry<'a> {
    pub owner: &'a str,
    pub balance: i64,
}

pub fn sum_balances<'a>(entries: &'a [LedgerEntry<'a>]) -> i64 {
    let mut totals = Vec::new();
    'outer: for entry in entries {
        if entry.balance < 0 {
            break 'outer;
        }
        totals.push(entry.balance);
    }
    let marker = 'x';
    let empty = "";
    let tag = r#"ledger-raw"#;
    let _ = (marker, empty, tag);
    totals.into_iter().reduce(|acc, val| acc + val).unwrap()
}
"""

RS_LEDGER_CAND = RS_LEDGER_BASE

GO_UNSUPPORTED = """package main

func main() {}
"""

README_NON_CODE = """# Sample Repo
Just documentation.
"""


ORIGIN_URL = "https://github.com/example/repo"

# ---------------------------------------------------------------------------
# Leak-regression fixtures: one file per supported language. Every secret name or
# string carries the marker "zqx" so a single scan finds anything left readable.
# ---------------------------------------------------------------------------

SECRET_MARKER = "zqx"

LEAK_PY = """#!/usr/bin/env python3
\"\"\"Module docstring zqxmoduledoc.\"\"\"
from dataclasses import dataclass
from typing import Annotated, Protocol

# comment zqxcomment


def zqx_decorator(*, zqx_deco_kw):
    def wrap(fn):
        return fn
    return wrap


@dataclass
class ZqxInvoice:
    \"\"\"Class docstring zqxclassdoc.\"\"\"

    zqx_amount: Annotated[int, "zqxannotationstring"] = 0


class ZqxProto(Protocol):
    def zqx_method(self, zqx_proto_param: int, /, zqx_kwonly: str = "zqxdefault") -> None: ...


@zqx_decorator(zqx_deco_kw="zqxdecoratorstring")
def zqx_charge(zqx_customer: str, *zqx_args: int, zqx_retry: int = 3, **zqx_kwargs: str) -> "ZqxInvoice":
    \"\"\"Charge docstring zqxchargedoc.\"\"\"
    zqx_other = object()
    zqx_other.zqx_dynamic_attr = 1
    zqx_other.zqx_ledger_attr += 1
    for zqx_obj in [zqx_other]:
        zqx_obj.zqx_new_attr = 2
    zqx_msg = f"hi {zqx_customer!r} {zqx_retry:%Y-%m-zqxfmt} {zqx_retry:>{zqx_retry}zqxwidth}"
    zqx_raw = rb"zqxraw\\bytes"
    zqx_multi = \"\"\"zqxmulti
    line\"\"\"
    zqx_joined = "zqxadjacent " "zqxconcat"
    return ZqxInvoice(zqx_amount=len(zqx_msg + zqx_raw.decode() + zqx_multi + zqx_joined))


def zqx_match(zqx_cmd):
    match zqx_cmd:
        case {"zqxkey": zqx_val, **zqx_rest}:
            return zqx_val, zqx_rest
        case ZqxInvoice(zqx_amount=zqx_amt):
            return zqx_amt
    if (zqx_walrus := len(zqx_cmd)) > 1:
        return [zqx_c for zqx_c in zqx_cmd if zqx_c]
    try:
        pass
    except ValueError as zqx_err:
        raise zqx_err
    return lambda zqx_lam, *zqx_lam_rest: zqx_lam
"""

LEAK_TS = """// comment zqxcomment
/* block zqxblock */
export type ZqxHandler = (zqxCustomerName: string, zqxInvoiceTotal: number) => void;
export type ZqxCtor = abstract new (zqxCtorTypeArg: string) => ZqxApi;
export interface ZqxApi {
  [zqxLookupKey: string]: number;
  (zqxCallArgSecret: string): void;
  new (zqxCtorArgSecret: string): ZqxApi;
  zqxMethodSig(zqxSigParam: number): void;
  readonly zqxProp: string;
}
export type ZqxTuple = [zqxFirst: string, zqxSecond?: number, ...zqxRest: boolean[]];
export function zqxIsThing(zqxValue: unknown): zqxValue is ZqxApi { return true; }
export function zqxAssert(zqxCond: unknown): asserts zqxCond {}
export function zqxOverload(zqxOverA: string): string;
export function zqxOverload(zqxOverB: number): number;
export function zqxOverload(zqxImpl: any): any { return zqxImpl; }
declare function zqxAmbient(zqxAmbientParam: string): void;
export type ZqxCond<ZqxT> = ZqxT extends Array<infer ZqxElem> ? ZqxElem : never;
export type ZqxMapped = { [ZqxKey in "zqxmappedkey"]: number };
export type ZqxTemplate = `zqx-${string}-zqxtail`;
declare module "zqx-ambient-module" { export const zqxAmbientConst: number; }
export type ZqxSelf = typeof import("zqxapp/zqxtypes");
export function zqxDecor(..._zqxDecorArgs: unknown[]): any { return () => undefined; }

@zqxDecor("zqxdecoratorstring")
export abstract class ZqxBase {
  @zqxDecor() zqxDecorated = "zqxfieldstring";
  static #zqxPrivate = 1;
  constructor(private readonly zqxSvc: string, public zqxOpt?: number) {}
  abstract zqxDoIt(zqxAbstractParam: string): void;
  @zqxDecor() zqxMethod(@zqxDecor() zqxDecoratedParam: string): string { return zqxDecoratedParam; }
  get zqxAccessor() { return 1; }
  set zqxAccessor(zqxSetVal: number) {}
}
export enum ZqxColor { ZqxRed = "zqxredvalue", ZqxBlue = 2 }
export namespace ZqxNs { export const zqxInner = 1; }
export const zqxExportsLike: any = {};
zqxExportsLike.zqxAssignedProp = 5;
zqxExportsLike.zqxLedgerAttr += 1;
module.exports.zqxCjsName = 1;
export const zqxRegex = /zqxregex-\\d+/gi;
export const zqxTpl = `zqx ${zqxRegex.source} zqxtpl`;
export const zqxObj = { "zqx-quoted-key": 1, zqxPlainKey: 2, [`zqxcomputed${1}`]: 3 };
"""

LEAK_TSX = """import { useState } from "react";
import type { ZqxApi } from "zqxapp/zqxtypes";
import { zqxDecor } from "zqxapp/zqxtypes.js";

// comment zqxcomment
interface ZqxProps {
  zqxTitle: string;
  "zqx-quoted": number;
  onZqxClick?: (zqxEvent: Event) => void;
}

export function ZqxWidget({ zqxTitle, onZqxClick }: ZqxProps) {
  const [zqxActive, zqxSetActive] = useState(false);
  const zqxLabel = `Click zqxtemplate ${zqxTitle} now`;
  const zqxRe = /zqx-pattern\\d+/gi;
  const zqxApi: ZqxApi | undefined = undefined;
  zqxDecor(zqxRe, zqxApi, onZqxClick);
  return (
    <div className="zqx-class" data-zqx-testid="zqxtid" data-customer-ssn="zqxssn" aria-label="zqxarialabel">
      {/* jsx comment zqxjsxcomment */}
      Hello Zqx World
      <ZqxInner zqxPropName="zqxpropvalue" {...{ zqxSpread: 1 }}>text &amp; zqxentity</ZqxInner>
      <a href="https://zqx.example.com">zqx link</a>
      <form>
        <input type="text" value={zqxLabel} />
        <button onClick={() => zqxSetActive(!zqxActive)}>go</button>
      </form>
      <svg:rect xlink:href="zqxsvg" />
    </div>
  );
}

function ZqxInner(zqxInnerProps: { zqxPropName?: string; children?: unknown }) {
  return <span>{String(zqxInnerProps.children)}</span>;
}
"""

LEAK_JSX = """const zqxTypes = require("zqxapp/zqxtypes");
const zqxLazy = () => import("zqxui/zqxwidget");
jest.mock("zqxapp/zqxtypes");
vi.mock("zqxui/zqxwidget.tsx");

// comment zqxcomment
function zqxDecor() { return (zqxTarget) => zqxTarget; }

@zqxDecor("zqxdecoratorstring")
class ZqxClass {
  #zqxPriv = 1;
  static zqxStatic = "zqxstaticstring";
  get zqxAccessor() { return this.#zqxPriv; }
  zqxMethod(zqxParam, { zqxDestructured } = {}) { return [zqxParam, zqxDestructured, zqxTypes, zqxLazy]; }
}

const zqxOther = {};
zqxOther.zqxLedgerAttr += 1;
zqxOther.zqxNewAttrSecret = 2;
module.exports.zqxCjsName = 1;
const zqxView = <p data-zqx-id="zqxid" aria-hidden="true">zqx text <b>zqx bold</b></p>;
const zqxRe = /zqx[a-z]+/u;
const zqxTpl = `zqx ${zqxOther} tail zqxtail`;
export { ZqxClass, zqxView, zqxRe, zqxTpl };
"""

LEAK_RS = """//! crate doc zqxcratedoc
/// doc comment zqxdoc
/* block zqxblock */
use std::collections::HashMap;

macro_rules! zqx_macro { ($zqx_arg:expr) => { $zqx_arg + 1 }; }

#[derive(Debug)]
#[serde(rename = "zqxrename")]
pub struct ZqxEngine<'zqx_life> { pub zqx_field: &'zqx_life str }

pub enum ZqxKind { ZqxUnit, ZqxTuple(i32), ZqxNamed { zqx_variant_field: u8 } }

pub trait ZqxShape { fn zqx_area(&self) -> f64; const ZQX_NAME: &'static str; type ZqxOut; }

#[cfg(feature = "zqxfeature")]
fn zqx_cfg() {}

mod zqx_nested { pub fn zqx_deep() {} }
use zqx_nested::zqx_deep as zqx_renamed;

impl<'a> ZqxEngine<'a> {
    pub fn zqx_run(&self, zqx_input: &str) -> Result<(), String> {
        let zqx_name = "zqxstring";
        println!("hello {zqx_name} {}", self.zqx_field);
        let zqx_char = 'q';
        let zqx_bytes = b"zqxbytes";
        let zqx_raw = r#"zqxraw"#;
        // comment zqxcomment
        let zqx_map: HashMap<String, i32> = HashMap::new();
        'zqx_outer: for zqx_i in 0..3 { if zqx_i > 1 { break 'zqx_outer; } }
        let zqx_closure = |zqx_a, (zqx_b, zqx_c): (i32, i32)| zqx_a + zqx_b + zqx_c;
        let ZqxKind::ZqxNamed { zqx_variant_field: zqx_fv } = ZqxKind::ZqxNamed { zqx_variant_field: 1 } else { return Ok(()) };
        let _ = (zqx_char, zqx_bytes, zqx_raw, zqx_map, zqx_closure, zqx_fv, zqx_macro!(1), zqx_renamed());
        match zqx_input.len() { 0 => Ok(()), 1 => Err("zqxerr".into()), _ => Ok(()) }
    }
}
"""

LEAK_WGSL = """// comment zqxcomment
/* block zqxblock /* nested zqxnested */ still zqxblock */
struct ZqxVertexOut {
    @builtin(position) zqx_clip: vec4<f32>,
    @location(0) zqx_uv: vec2<f32>,
};
type ZqxPalette = array<vec3<f32>, 4>;
@id(0) override zqx_block: u32 = 64u;
@group(0) @binding(0) var<uniform> zqx_camera: mat4x4<f32>;
@group(0) @binding(1) var zqx_tex: texture_2d<f32>;
@group(0) @binding(2) var zqx_sampler: sampler;
@group(0) @binding(3) var<storage, read_write> zqx_buffer: array<u32>;
var<private> zqx_counter: i32;
var<workgroup> zqx_tile: array<f32, 64>;
fn zqx_helper(zqx_input: f32, zqx_out_ptr: ptr<function, f32>) -> f32 {
    let zqx_doubled = zqx_input * 2.0;
    var zqx_acc = zqx_doubled;
    for (var zqx_i: i32 = 0; zqx_i < 4; zqx_i++) { zqx_acc += f32(zqx_i); }
    loop { if zqx_acc > 10.0 { break; } zqx_acc = zqx_acc + 1.0; continuing { break if zqx_acc > 5.0; } }
    switch zqx_counter { case 1, 2: { zqx_acc = 0.0; } default: {} }
    *zqx_out_ptr = zqx_acc;
    return max(zqx_acc, 0.0);
}
@vertex
fn zqx_vs(@builtin(vertex_index) zqx_idx: u32, zqx_model: ZqxVertexOut) -> ZqxVertexOut {
    var zqx_result: ZqxVertexOut;
    zqx_result.zqx_clip = zqx_camera * vec4<f32>(zqx_model.zqx_uv, 0.0, 1.0);
    zqx_result.zqx_uv = zqx_model.zqx_uv.xy;
    var zqx_tmp = f32(zqx_idx);
    _ = zqx_helper(1.0, &zqx_tmp);
    return zqx_result;
}
@fragment
fn zqx_fs(zqx_in: ZqxVertexOut) -> @location(0) vec4<f32> {
    return textureSample(zqx_tex, zqx_sampler, zqx_in.zqx_uv);
}
@compute @workgroup_size(8, 8, 1)
fn zqx_cs(@builtin(global_invocation_id) zqx_gid: vec3<u32>) {
    let zqx_len = arrayLength(&zqx_buffer);
    let zqx_p: ZqxPalette = ZqxPalette();
    zqx_tile[zqx_gid.x] = f32(zqx_block) + zqx_p[0].r;
    zqx_buffer[zqx_gid.x] = select(1u, 2u, zqx_gid.y > 0u);
}
"""

# Current WGSL the published grammar predates (const, alias, atomic<T>, call
# statements, ...): the file parses with errors.
WGSL_MODERN_SYNTAX = """enable f16;
diagnostic(off, derivative_uniformity);
const zqx_scale: f32 = 2.0; // zqx_error_region_line_comment
alias /* zqx_error_region_block */ ZqxVec = vec3<f32>;
const_assert zqx_scale > 1.0;
var<workgroup> zqx_hits: atomic<u32>;
struct ZqxCounters { zqx_total: atomic<u32>, zqx_mean: f32 }
fn zqx_bump(zqx_ptr: ptr<workgroup, atomic<u32>>) -> u32 {
    const zqx_local = 3;
    let zqx_arr = array(1, 2, zqx_local);
    var zqx_n = 0;
    zqx_n--;
    let zqx_v: ZqxVec = ZqxVec(zqx_scale);
    let zqx_frac = frexp(zqx_v.x).fract;
    workgroupBarrier();
    zqx_store(zqx_n);
    return atomicAdd(zqx_ptr, 1u);
}
fn zqx_store(zqx_value: i32) {}
"""

LEAK_FILES: dict[str, str] = {
    "zqxpkg/zqxbilling.py": LEAK_PY,
    "zqxapp/zqxtypes.ts": LEAK_TS,
    "zqxui/zqxwidget.tsx": LEAK_TSX,
    "zqxlib/zqxcjs.jsx": LEAK_JSX,
    "zqxcrate/zqxengine.rs": LEAK_RS,
    "zqxshaders/zqxblur.wgsl": LEAK_WGSL,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")


def init_git_repo(root: Path, files: dict[str, str], symlinks: dict[str, str] | None = None) -> Path:
    """Create a temporary git repository populated and committed with ``files``."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    for rel_path, content in sorted(files.items()):
        dest = root / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    if symlinks:
        for rel_path, target in sorted(symlinks.items()):
            dest = root / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.symlink_to(target)
    _git(root, "add", "-A")
    _git(
        root,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-q",
        "-m",
        "initial",
    )
    return root


def write_fake_gh(bin_dir: Path, log_file: Path, list_payload: list[dict[str, object]], created_url: str) -> Path:
    """Create a fake ``gh`` script that logs invocations and returns canned JSON."""
    gh_path = bin_dir / "gh"
    script = f"""#!{sys.executable}
import json
import sys
from pathlib import Path

log_file = Path({str(log_file)!r})
argv = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(argv) + "\\n")

if argv[:2] == ["issue", "list"]:
    print(json.dumps({list_payload!r}))
    sys.exit(0)
if argv[:2] == ["issue", "create"]:
    print({created_url!r})
    sys.exit(0)
sys.stderr.write("unexpected gh command\\n")
sys.exit(1)
"""
    gh_path.write_text(script, encoding="utf-8")
    gh_path.chmod(gh_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return gh_path


def run_cli(
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    script: Path = GARBLE_SCRIPT,
) -> subprocess.CompletedProcess[str]:
    """Run ``garble.py`` (or a copy of it) directly using the active interpreter."""
    return subprocess.run(
        [sys.executable, str(script), *argv],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def script_copy_with_origin(root: Path, origin_url: str) -> Path:
    """Copy ``garble.py`` into a temp git repo whose ``origin`` is ``origin_url``.

    Issue filing resolves the repo from the git checkout that hosts the script, so
    running the copy keeps these tests independent of the real repo's remote.
    """
    repo = init_git_repo(root / "script_repo", {"README.md": "script host\n"})
    _git(repo, "remote", "add", "origin", origin_url)
    copy = repo / "garble.py"
    copy.write_bytes(GARBLE_SCRIPT.read_bytes())
    return copy


def gh_calls(log_file: Path) -> list[list[str]]:
    """Return every logged fake-``gh`` invocation as an argv list."""
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]


def repo_args(calls: list[list[str]]) -> list[str]:
    """Return the value passed to ``--repo`` in each logged call."""
    return [call[call.index("--repo") + 1] for call in calls if "--repo" in call]


def snapshot_tree(root: Path) -> dict[str, bytes]:
    """Return a sorted mapping of relative POSIX path -> file bytes under ``root``."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@dataclasses.dataclass(frozen=True)
class GarbleRun:
    """Result of garbling a temporary checkout in-process."""

    out_dir: Path
    map_data: dict[str, dict[str, str]]
    summary: dict[str, object]
    exit_code: int

    def read(self, rel_path: str) -> str:
        """Return the garbled text of the original ``rel_path``."""
        gpath = self.map_data["paths"][rel_path]
        return (self.out_dir / "tree" / gpath).read_text(encoding="utf-8")

    def token(self, name: str) -> str:
        """Return the identifier token allocated for ``name``."""
        return self.map_data["identifiers"][name]


def garble_files(
    root: Path,
    files: dict[str, str],
    base_files: dict[str, str] | None = None,
) -> GarbleRun:
    """Commit ``files`` (and optionally ``base_files``) under ``root`` and garble them."""
    candidate = init_git_repo(root / "candidate", files)
    base = init_git_repo(root / "base", base_files) if base_files is not None else None
    out_dir = root / "out"
    map_file = root / "map.json"
    summary, code = garble.run_garble(candidate, base, out_dir, map_file)
    map_data = json.loads(map_file.read_text(encoding="utf-8"))
    return GarbleRun(out_dir=out_dir, map_data=map_data, summary=summary, exit_code=code)


def output_texts(out_dir: Path) -> dict[str, str]:
    """Return every file under ``out_dir`` as ``{relative path: text}``."""
    return {
        path.relative_to(out_dir).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(out_dir.rglob("*"))
        if path.is_file()
    }


# ---------------------------------------------------------------------------
# Test suite
# ---------------------------------------------------------------------------


class GarbleEndToEndTests(unittest.TestCase):
    """End-to-end verification across Python, TypeScript/TSX, Rust, and diffs."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

        self.base_files: dict[str, str] = {
            "auth/__init__.py": PY_AUTH_INIT,
            "auth/login.py": PY_AUTH_LOGIN_BASE,
            "auth/legacy.py": PY_DELETED_BASE,
            "ui/badge.ts": TS_BADGE_BASE,
            "core/mod.rs": RS_MOD_CAND,
            "core/ledger.rs": RS_LEDGER_BASE,
            "README.md": README_NON_CODE,
        }
        self.cand_files: dict[str, str] = {
            "auth/__init__.py": PY_AUTH_INIT,
            "auth/login.py": PY_AUTH_LOGIN_CAND,
            "app.py": PY_APP_CAND,
            "ui/index.ts": TS_INDEX_CAND,
            "ui/badge.ts": TS_BADGE_CAND,
            "ui/widget.tsx": TSX_WIDGET_CAND,
            "core/mod.rs": RS_MOD_CAND,
            "core/ledger.rs": RS_LEDGER_CAND,
            "tools/helper.go": GO_UNSUPPORTED,
            "README.md": README_NON_CODE,
        }

        self.base_dir = init_git_repo(self.root / "base", self.base_files)
        self.cand_dir = init_git_repo(
            self.root / "cand",
            self.cand_files,
            symlinks={"auth/link.py": "login.py"},
        )
        self.out_dir = self.root / "out"
        self.map_file = self.root / "map.json"

        self.summary, self.exit_code = garble.run_garble(
            candidate_dir=self.cand_dir,
            base_dir=self.base_dir,
            out_dir=self.out_dir,
            map_file=self.map_file,
        )
        self.map_data = json.loads(self.map_file.read_text(encoding="utf-8"))
        self.ident_map: dict[str, str] = self.map_data["identifiers"]
        self.string_map: dict[str, str] = self.map_data["strings"]
        self.path_map: dict[str, str] = self.map_data["paths"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _read_garbled(self, orig_rel_path: str) -> str:
        gpath = self.path_map[orig_rel_path]
        return (self.out_dir / "tree" / gpath).read_text(encoding="utf-8")

    def test_exit_code_and_summary_counts(self) -> None:
        self.assertEqual(self.exit_code, 0)
        self.assertEqual(self.summary["garble_errors"], [])
        self.assertEqual(self.summary["parse_errors"], [])
        self.assertEqual(
            self.summary["supported"],
            {"python": 3, "rust": 2, "tsx": 1, "typescript": 2},
        )
        self.assertEqual(
            self.summary["unsupported"],
            {"Go": {"extensions": [".go"], "files": 1}},
        )
        self.assertEqual(self.summary["omitted_non_code"], 1)
        self.assertEqual(self.summary["skipped_symlinks"], 1)
        # Unsupported Go file must not appear in output tree or path map.
        self.assertNotIn("tools/helper.go", self.path_map)
        self.assertFalse(any(p.suffix == ".go" for p in (self.out_dir / "tree").rglob("*")))

    def test_consistent_renaming_across_files_and_trees(self) -> None:
        verify_tok = self.ident_map["verify_login"]
        badge_tok = self.ident_map["formatBadge"]
        self.assertTrue(verify_tok.startswith("f"))
        self.assertTrue(badge_tok.startswith("f"))
        self.assertTrue(self.ident_map["BadgeProps"].startswith("t"))
        self.assertTrue(self.ident_map["LedgerEntry"].startswith("t"))

        login_code = self._read_garbled("auth/login.py")
        app_code = self._read_garbled("app.py")
        self.assertIn(f"def {verify_tok}(", login_code)
        self.assertIn(verify_tok, app_code)
        self.assertNotIn("verify_login", login_code)
        self.assertNotIn("verify_login", app_code)

        badge_code = self._read_garbled("ui/badge.ts")
        widget_code = self._read_garbled("ui/widget.tsx")
        self.assertIn(f"function {badge_tok}(", badge_code)
        self.assertIn(badge_tok, widget_code)
        self.assertNotIn("formatBadge", badge_code)
        self.assertNotIn("formatBadge", widget_code)

    def test_builtins_and_external_apis_kept(self) -> None:
        login_code = self._read_garbled("auth/login.py")
        # Builtins & external dict method kept; param named like builtin `id` kept.
        self.assertIn("def " + self.ident_map["verify_login"] + "(id: str,", login_code)
        self.assertIn(".get(id)", login_code)
        self.assertIn("sorted([", login_code)
        self.assertIn("len(", login_code)
        self.assertNotIn("id", self.ident_map)

        badge_code = self._read_garbled("ui/badge.ts")
        self.assertIn("console.log(", badge_code)

        widget_code = self._read_garbled("ui/widget.tsx")
        self.assertIn('import { useState } from "react";', widget_code)
        self.assertIn('import { readFileSync } from "node:fs";', widget_code)
        self.assertIn('import { parse } from "@scope/pkg";', widget_code)
        self.assertIn("useState(false)", widget_code)
        self.assertNotIn("useState", self.ident_map)

        ledger_code = self._read_garbled("core/ledger.rs")
        self.assertIn("Vec::new()", ledger_code)
        self.assertIn(".unwrap()", ledger_code)
        self.assertIn("'x'", ledger_code)
        self.assertIn('""', ledger_code)
        # Raw string delimiter preserved.
        raw_tok = self.string_map["ledger-raw"]
        self.assertIn(f'r#"{raw_tok}"#', ledger_code)

    def test_strings_interpolations_docstrings_and_regex(self) -> None:
        # Identical string content ("missing") gets the exact same token across Python and TS.
        missing_tok = self.string_map["missing"]
        self.assertRegex(missing_tok, r"^s[1-9][0-9]*$")
        self.assertIn(f'"{missing_tok}"', self._read_garbled("auth/login.py"))
        self.assertIn(f'"{missing_tok}"', self._read_garbled("app.py"))
        self.assertIn(f'"{missing_tok}"', self._read_garbled("ui/badge.ts"))
        self.assertNotIn("missing", self._read_garbled("auth/login.py"))

        # Python f-string interpolations are garbled as code.
        login_code = self._read_garbled("auth/login.py")
        prefix_tok = self.ident_map["prefix"]
        ordered_tok = self.ident_map["ordered"]
        stored_tok = self.ident_map["stored"]
        self.assertIn(f"{{{prefix_tok}}}{{len({ordered_tok})}}", login_code)
        self.assertIn(f"{{{stored_tok}}}", login_code)

        # Docstring text is replaced with sN, delimiters kept.
        self.assertNotIn("Handle credential verification", login_code)
        self.assertIn('"""s', login_code)

        # TS template literal interpolations garbled as code, regex pattern garbled & flags kept.
        badge_code = self._read_garbled("ui/badge.ts")
        props_tok = self.ident_map["props"]
        label_tok = self.ident_map["label"]
        count_tok = self.ident_map["count"]
        self.assertIn(f"${{{props_tok}.{label_tok}}}", badge_code)
        self.assertIn(f"${{{props_tok}.{count_tok} + 1}}", badge_code)
        regex_tok = self.string_map["^badge-[0-9]+$"]
        self.assertIn(f"/{regex_tok}/gi", badge_code)

        # JSX text garbled and JSX expression garbled as code.
        widget_code = self._read_garbled("ui/widget.tsx")
        self.assertNotIn("Status Header", widget_code)
        self.assertIn(self.string_map["Status Header"], widget_code)
        self.assertIn(f"{{{self.ident_map['title']}}}", widget_code)

    def test_comments_removed_and_shebang_kept(self) -> None:
        login_code = self._read_garbled("auth/login.py")
        self.assertTrue(login_code.startswith("#!/usr/bin/env python3\n"))
        self.assertNotIn("Verify incoming user credentials", login_code)

        badge_code = self._read_garbled("ui/badge.ts")
        self.assertNotIn("Candidate badge helper", badge_code)
        self.assertNotIn("block comment", badge_code)

        ledger_code = self._read_garbled("core/ledger.rs")
        self.assertNotIn("Ledger storage module", ledger_code)
        self.assertNotIn("Holds account balances", ledger_code)
        self.assertNotIn("Block", ledger_code)

    def test_line_counts_preserved_and_every_file_reparses(self) -> None:
        for rel_path, orig_content in self.cand_files.items():
            suffix = Path(rel_path).suffix.lower()
            if suffix not in garble.SUPPORTED_EXTENSIONS:
                continue
            garbled_content = self._read_garbled(rel_path)
            self.assertEqual(
                orig_content.count("\n"),
                garbled_content.count("\n"),
                f"newline count mismatch for {rel_path}",
            )
            self.assertEqual(
                len(orig_content.splitlines()),
                len(garbled_content.splitlines()),
                f"splitlines count mismatch for {rel_path}",
            )
            lang = garble.SUPPORTED_EXTENSIONS[suffix]
            tree = garble.get_parser(lang).parse(garbled_content.encode("utf-8"))
            self.assertFalse(tree.root_node.has_error, f"re-parse failed for {rel_path}")

    def test_paths_match_module_identifiers_and_conventional_stems_kept(self) -> None:
        auth_tok = self.ident_map["auth"]
        login_tok = self.ident_map["login"]
        ui_tok = self.ident_map["ui"]
        core_tok = self.ident_map["core"]
        ledger_tok = self.ident_map["ledger"]

        self.assertEqual(self.path_map["auth/__init__.py"], f"{auth_tok}/__init__.py")
        self.assertEqual(self.path_map["auth/login.py"], f"{auth_tok}/{login_tok}.py")
        self.assertEqual(self.path_map["ui/index.ts"], f"{ui_tok}/index.ts")
        self.assertEqual(self.path_map["core/mod.rs"], f"{core_tok}/mod.rs")
        self.assertEqual(self.path_map["core/ledger.rs"], f"{core_tok}/{ledger_tok}.rs")

        # Python import statement uses the exact same tokens as the garbled path.
        app_code = self._read_garbled("app.py")
        self.assertIn(f"from {auth_tok}.{login_tok} import {self.ident_map['verify_login']}", app_code)

        # Rust mod declaration uses the exact same token as the garbled path.
        mod_code = self._read_garbled("core/mod.rs")
        self.assertIn(f"pub mod {ledger_tok};", mod_code)

        # TS internal relative specifier reuses the path token.
        index_code = self._read_garbled("ui/index.ts")
        self.assertIn(f'"./{self.ident_map["badge"]}"', index_code)

    def test_change_diff_modified_added_deleted(self) -> None:
        diff_text = (self.out_dir / "change.diff").read_text(encoding="utf-8")
        g_login = self.path_map["auth/login.py"]
        g_badge = self.path_map["ui/badge.ts"]
        g_app = self.path_map["app.py"]
        g_deleted = self.path_map["auth/legacy.py"]
        g_ledger = self.path_map["core/ledger.rs"]

        # Modified files present.
        self.assertIn(f"--- a/{g_login}\n+++ b/{g_login}\n", diff_text)
        self.assertIn(f"--- a/{g_badge}\n+++ b/{g_badge}\n", diff_text)
        # Added file uses /dev/null as source.
        self.assertIn(f"--- /dev/null\n+++ b/{g_app}\n", diff_text)
        # Deleted file uses /dev/null as destination and has its symbols garbled.
        self.assertIn(f"--- a/{g_deleted}\n+++ /dev/null\n", diff_text)
        self.assertNotIn("legacy_cleanup", diff_text)
        self.assertIn(self.ident_map["legacy_cleanup"], diff_text)
        # Unchanged file omitted from diff.
        self.assertNotIn(g_ledger, diff_text)

    def test_byte_identical_determinism_across_runs(self) -> None:
        out_dir_2 = self.root / "out2"
        map_file_2 = self.root / "map2.json"
        summary_2, exit_code_2 = garble.run_garble(
            candidate_dir=self.cand_dir,
            base_dir=self.base_dir,
            out_dir=out_dir_2,
            map_file=map_file_2,
        )
        self.assertEqual(exit_code_2, 0)
        self.assertEqual(self.summary, summary_2)
        self.assertEqual(self.map_file.read_bytes(), map_file_2.read_bytes())
        self.assertEqual(snapshot_tree(self.out_dir), snapshot_tree(out_dir_2))

    def test_reveal_round_trip(self) -> None:
        g_login = self.path_map["auth/login.py"]
        verify_tok = self.ident_map["verify_login"]
        missing_tok = self.string_map["missing"]
        doc_key = next(k for k in self.string_map if "\n" in k)
        doc_tok = self.string_map[doc_key]

        finding = (
            f"Bug in {g_login}:12 inside {verify_tok}: returns {missing_tok} "
            f"(doc {doc_tok}) and ignores unknown v9999 / s9999."
        )
        proc = run_cli(["reveal", "--map", str(self.map_file)], stdin_text=finding)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        expected_doc = doc_key.replace("\n", "\\n")
        expected_text = (
            f"Bug in auth/login.py:12 inside verify_login: returns missing "
            f"(doc {expected_doc}) and ignores unknown v9999 / s9999."
        )
        self.assertEqual(proc.stdout, expected_text)

        # Also verify reveal with explicit --in and --out files.
        in_file = self.root / "finding.txt"
        out_file = self.root / "revealed.txt"
        in_file.write_text(finding, encoding="utf-8")
        proc_io = run_cli(
            ["reveal", "--map", str(self.map_file), "--in", str(in_file), "--out", str(out_file)]
        )
        self.assertEqual(proc_io.returncode, 0, proc_io.stderr)
        self.assertEqual(out_file.read_text(encoding="utf-8"), expected_text)


class GarbleEdgeCaseTests(unittest.TestCase):
    """Focused tests for CLI guards, issue filing, token collisions, and edge syntax."""

    def test_rejects_map_inside_out_and_non_empty_out_and_non_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_git_repo(root / "repo", {"main.py": "def helper():\n    return 1\n"})
            non_git = root / "plain_dir"
            non_git.mkdir()

            # Non-git directory -> exit 2.
            proc = run_cli([
                "garble",
                "--candidate",
                str(non_git),
                "--out",
                str(root / "out1"),
                "--map",
                str(root / "map1.json"),
            ])
            self.assertEqual(proc.returncode, 2)

            # --map inside --out -> exit 2.
            out_dir = root / "out2"
            proc = run_cli([
                "garble",
                "--candidate",
                str(repo),
                "--out",
                str(out_dir),
                "--map",
                str(out_dir / "nested" / "map.json"),
            ])
            self.assertEqual(proc.returncode, 2)

            # Non-empty --out -> exit 2.
            non_empty = root / "out3"
            non_empty.mkdir()
            (non_empty / "existing.txt").write_text("occupied", encoding="utf-8")
            proc = run_cli([
                "garble",
                "--candidate",
                str(repo),
                "--out",
                str(non_empty),
                "--map",
                str(root / "map3.json"),
            ])
            self.assertEqual(proc.returncode, 2)

    def test_token_collision_with_kept_names_and_private_fields_and_lifetimes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_git_repo(
                root / "repo",
                {
                    "client.py": (
                        "def fetch(api):\n"
                        "    return api.v1.f1.s1(v2='line1 \\\nline2')\n"
                    ),
                    "box.js": (
                        "class SecretBox {\n"
                        "  #hidden = 1;\n"
                        "  read() { return this.#hidden; }\n"
                        "}\n"
                        "const metaUrl = import.meta.url;\n"
                        "const x = 1/*inline*/+2;\n"
                    ),
                    "lifetimes.rs": (
                        "pub fn pick<'a>(first: &'a str, fallback: &'static str) -> &'a str {\n"
                        "    let _ = fallback;\n"
                        "    first\n"
                        "}\n"
                    ),
                },
            )
            out_dir = root / "out"
            map_file = root / "map.json"
            summary, code = garble.run_garble(repo, None, out_dir, map_file)
            self.assertEqual(code, 0)
            self.assertEqual(summary["garble_errors"], [])

            map_data = json.loads(map_file.read_text(encoding="utf-8"))
            ident_values = set(map_data["identifiers"].values())
            string_values = set(map_data["strings"].values())
            # Kept external attribute names v1, f1, s1 must never be allocated as tokens.
            self.assertNotIn("v1", ident_values)
            self.assertNotIn("f1", ident_values)
            self.assertNotIn("s1", string_values)

            # JS private field becomes #<token> and reveals back cleanly.
            hidden_tok = map_data["identifiers"]["hidden"]
            box_garbled = (out_dir / "tree" / map_data["paths"]["box.js"]).read_text(encoding="utf-8")
            self.assertIn(f"#{hidden_tok}", box_garbled)
            self.assertIn("import.meta.url", box_garbled)
            self.assertEqual(garble.reveal_text(f"#{hidden_tok}", map_data), "#hidden")

            # Rust lifetime 'a becomes '<token>, while 'static stays 'static.
            a_tok = map_data["identifiers"]["a"]
            rs_garbled = (out_dir / "tree" / map_data["paths"]["lifetimes.rs"]).read_text(encoding="utf-8")
            self.assertIn(f"'{a_tok}", rs_garbled)
            self.assertIn("'static", rs_garbled)
            self.assertEqual(garble.reveal_text(f"'{a_tok}", map_data), "'a")

    def test_best_effort_garble_on_original_parse_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_git_repo(
                root / "repo",
                {"broken.py": "def broken_fn(:\n    secret = 'val'\n"},
            )
            out_dir = root / "out"
            map_file = root / "map.json"
            summary, code = garble.run_garble(repo, None, out_dir, map_file)
            self.assertEqual(code, 0)
            self.assertEqual(summary["parse_errors"], ["broken.py"])
            self.assertEqual(summary["garble_errors"], [])

    def test_parse_github_repo_https_and_ssh(self) -> None:
        self.assertEqual(
            garble.parse_github_repo("https://github.com/octocat/hello-world.git"),
            "octocat/hello-world",
        )
        self.assertEqual(
            garble.parse_github_repo("https://github.com/octocat/hello-world"),
            "octocat/hello-world",
        )
        self.assertEqual(
            garble.parse_github_repo("git@github.com:octocat/hello-world.git"),
            "octocat/hello-world",
        )
        self.assertEqual(
            garble.parse_github_repo("ssh://git@github.com/octocat/hello-world.git"),
            "octocat/hello-world",
        )

    def test_file_issues_with_base_covers_only_changed_unsupported_files(self) -> None:
        shared = {
            "main.py": "def compute(val):\n    return val + 1\n",
            "tools/build.sh": "#!/bin/sh\necho build\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = init_git_repo(root / "base", shared)
            candidate = init_git_repo(root / "candidate", {**shared, "cmd/new.go": "package cmd\n"})
            script = script_copy_with_origin(root, ORIGIN_URL)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            log_file = root / "gh.log"
            write_fake_gh(bin_dir, log_file, [], "https://github.com/example/repo/issues/5")
            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"

            proc = run_cli(
                [
                    "garble",
                    "--base",
                    str(base),
                    "--candidate",
                    str(candidate),
                    "--out",
                    str(root / "out"),
                    "--map",
                    str(root / "map.json"),
                    "--file-issues",
                ],
                env=env,
                script=script,
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            summary = json.loads(proc.stdout)
            self.assertEqual(sorted(summary["unsupported"]), ["Go", "Shell"])
            self.assertEqual(summary["unsupported_changed"], {"Go": {"extensions": [".go"], "files": 1}})
            self.assertEqual([issue["language"] for issue in summary["issues"]], ["Go"])
            calls = gh_calls(log_file)
            titles = [call[call.index("--title") + 1] for call in calls if call[:2] == ["issue", "create"]]
            self.assertEqual(titles, ["council garbler: support Go"])
            self.assertEqual(repo_args(calls), ["example/repo"] * len(calls))

    def test_file_issues_rejects_non_github_origin_without_calling_gh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_git_repo(root / "repo", {"cmd/new.go": "package cmd\n"})
            script = script_copy_with_origin(root, "git@gitlab.com:me/proj.git")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            log_file = root / "gh.log"
            write_fake_gh(bin_dir, log_file, [], "https://github.com/example/repo/issues/1")
            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"

            proc = run_cli(
                [
                    "garble",
                    "--candidate",
                    str(repo),
                    "--out",
                    str(root / "out"),
                    "--map",
                    str(root / "map.json"),
                    "--file-issues",
                ],
                env=env,
                script=script,
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            summary = json.loads(proc.stdout)
            self.assertEqual(summary["issues"], [])
            self.assertIn("gitlab.com", summary["issues_error"])
            self.assertEqual(gh_calls(log_file), [])

    def test_parse_github_repo_rejects_other_hosts_and_shapes(self) -> None:
        for remote in (
            "https://gitlab.com/me/proj.git",
            "git@gitlab.com:me/proj.git",
            "ssh://git@bitbucket.org/me/proj.git",
            "https://github.com.evil.example/me/proj",
            "https://example.com/github.com/me/proj",
            "https://github.com/me",
            "https://github.com/me/proj/extra",
            "git@github.com:me/proj/extra.git",
            "git@github.com:proj.git",
            "http://github.com/me/proj",
            "file:///srv/git/me/proj",
            "/srv/git/proj.git",
            "",
        ):
            with self.subTest(remote=remote), self.assertRaises(ValueError):
                garble.parse_github_repo(remote)

    def test_file_issues_creates_and_deduplicates_open_and_closed(self) -> None:
        secret_rel_path = "private_client/secret_billing/invoice.go"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = init_git_repo(
                root / "repo",
                {
                    "main.py": "def compute(val):\n    return val + 1\n",
                    secret_rel_path: "package billing\nfunc Charge() {}\n",
                },
            )
            script = script_copy_with_origin(root, ORIGIN_URL)

            # Case 1: no existing issue -> creates one, body has no file paths.
            bin1 = root / "bin1"
            bin1.mkdir()
            log1 = root / "gh1.log"
            write_fake_gh(bin1, log1, [], "https://github.com/example/repo/issues/42")
            env1 = os.environ.copy()
            env1["PATH"] = f"{bin1}{os.pathsep}{env1.get('PATH', '')}"

            proc1 = run_cli(
                [
                    "garble",
                    "--candidate",
                    str(repo),
                    "--out",
                    str(root / "out1"),
                    "--map",
                    str(root / "map1.json"),
                    "--file-issues",
                ],
                env=env1,
                script=script,
            )
            self.assertEqual(proc1.returncode, 0, proc1.stderr)
            summary1 = json.loads(proc1.stdout)
            self.assertEqual(
                summary1["issues"],
                [{"language": "Go", "action": "created", "url": "https://github.com/example/repo/issues/42"}],
            )
            self.assertNotIn("issues_error", summary1)

            calls1 = gh_calls(log1)
            self.assertEqual(len(calls1), 2)
            self.assertEqual(repo_args(calls1), ["example/repo"] * 2)
            self.assertEqual(calls1[0][:2], ["issue", "list"])
            self.assertEqual(calls1[1][:2], ["issue", "create"])
            title_idx = calls1[1].index("--title") + 1
            body_idx = calls1[1].index("--body") + 1
            self.assertEqual(calls1[1][title_idx], "council garbler: support Go")
            body = calls1[1][body_idx]
            self.assertIn(".go", body)
            self.assertIn("1", body)
            self.assertNotIn("private_client", body)
            self.assertNotIn("secret_billing", body)
            self.assertNotIn("invoice.go", body)

            # Case 2 & 3: existing exact-title issue (both OPEN and CLOSED) -> never creates.
            for state_name in ("OPEN", "CLOSED"):
                bin_dir = root / f"bin_{state_name.lower()}"
                bin_dir.mkdir()
                log_file = root / f"gh_{state_name.lower()}.log"
                canned = [
                    {
                        "number": 7,
                        "title": "council garbler: support Go",
                        "url": "https://github.com/example/repo/issues/7",
                        "state": state_name,
                    }
                ]
                write_fake_gh(bin_dir, log_file, canned, "https://github.com/example/repo/issues/999")
                env = os.environ.copy()
                env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"

                proc = run_cli(
                    [
                        "garble",
                        "--candidate",
                        str(repo),
                        "--out",
                        str(root / f"out_{state_name.lower()}"),
                        "--map",
                        str(root / f"map_{state_name.lower()}.json"),
                        "--file-issues",
                    ],
                    env=env,
                    script=script,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                summary = json.loads(proc.stdout)
                self.assertEqual(
                    summary["issues"],
                    [{"language": "Go", "action": "exists", "url": "https://github.com/example/repo/issues/7"}],
                )
                calls = gh_calls(log_file)
                self.assertEqual(len(calls), 1, f"should not call issue create when {state_name} issue exists")
                self.assertEqual(repo_args(calls), ["example/repo"])

            # Case 4: gh failure sets issues_error, warns on stderr, keeps exit code 0.
            bin_fail = root / "bin_fail"
            bin_fail.mkdir()
            fail_gh = bin_fail / "gh"
            fail_gh.write_text("#!/bin/sh\necho 'auth expired' >&2\nexit 1\n", encoding="utf-8")
            fail_gh.chmod(0o755)
            env_fail = os.environ.copy()
            env_fail["PATH"] = f"{bin_fail}{os.pathsep}{env_fail.get('PATH', '')}"

            proc_fail = run_cli(
                [
                    "garble",
                    "--candidate",
                    str(repo),
                    "--out",
                    str(root / "out_fail"),
                    "--map",
                    str(root / "map_fail.json"),
                    "--file-issues",
                ],
                env=env_fail,
                script=script,
            )
            self.assertEqual(proc_fail.returncode, 0)
            self.assertIn("warning:", proc_fail.stderr)
            summary_fail = json.loads(proc_fail.stdout)
            self.assertIn("auth expired", summary_fail.get("issues_error", ""))


class GarbleLeakRegressionTests(unittest.TestCase):
    """A blind reviewer sees only ``--out``: nothing real may be readable there."""

    def test_no_secret_survives_in_any_supported_language(self) -> None:
        secrets = sorted({word for text in LEAK_FILES.values() for word in zqx_secrets(text)})
        self.assertGreater(len(secrets), 100)
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), LEAK_FILES, base_files={"unrelated.py": "value = 1\n"})
            self.assertEqual(run.summary["parse_errors"], [])
            self.assertEqual(run.summary["garble_errors"], [])
            self.assertEqual(run.exit_code, 0)

            outputs = output_texts(run.out_dir)
            self.assertIn("change.diff", outputs)
            self.assertEqual(len([name for name in outputs if name.startswith("tree/")]), len(LEAK_FILES))
            for name, text in outputs.items():
                self.assertNotIn(SECRET_MARKER, f"{name}\n{text}".lower(), f"marker left in {name}")
                for secret in secrets:
                    self.assertNotIn(secret, name, f"{secret!r} left in path {name}")
                    self.assertNotIn(secret, text, f"{secret!r} left in {name}")

            for rel_path, original in LEAK_FILES.items():
                garbled = run.read(rel_path)
                language = garble.SUPPORTED_EXTENSIONS[Path(rel_path).suffix]
                self.assertEqual(original.count("\n"), garbled.count("\n"), rel_path)
                self.assertEqual(len(original.splitlines()), len(garbled.splitlines()), rel_path)
                tree = garble.get_parser(language).parse(garbled.encode("utf-8"))
                self.assertFalse(tree.root_node.has_error, f"re-parse failed for {rel_path}")

            # Standard attributes, intrinsic elements and externals stay readable.
            tsx = run.read("zqxui/zqxwidget.tsx")
            self.assertIn("aria-label=", tsx)
            self.assertIn("<a href=", tsx)
            self.assertIn("<form>", tsx)
            self.assertIn('from "react"', tsx)
            self.assertIn("useState(false)", tsx)

    def test_leak_run_is_byte_identical_across_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = garble_files(Path(tmp) / "a", LEAK_FILES)
            second = garble_files(Path(tmp) / "b", LEAK_FILES)
            self.assertEqual(snapshot_tree(first.out_dir), snapshot_tree(second.out_dir))


class GarbleTypeScriptTests(unittest.TestCase):
    """R1: names inside type-only signatures are definitions like any other."""

    def test_type_only_parameter_names_are_garbled(self) -> None:
        names = [
            "customerName", "invoiceTotal", "lookupKey", "callArgSecret", "ctorArgSecret",
            "firstSecret", "secondSecret", "restSecret", "ctorTypeArg", "sigParam",
            "overloadSecret", "ambientParam",
        ]
        source = (
            "export type Handler = (customerName: string, invoiceTotal: number) => void;\n"
            "export type Ctor = abstract new (ctorTypeArg: string) => Api;\n"
            "export interface Api {\n"
            "  [lookupKey: string]: number;\n"
            "  (callArgSecret: string): void;\n"
            "  new (ctorArgSecret: string): Api;\n"
            "  method(sigParam: number): void;\n"
            "}\n"
            "export type Tup = [firstSecret: string, secondSecret?: number, ...restSecret: boolean[]];\n"
            "export function over(overloadSecret: string): string;\n"
            "export function over(x: any): any { return x; }\n"
            "declare function ambient(ambientParam: string): void;\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"types.ts": source})
            garbled = run.read("types.ts")
            self.assertEqual(run.summary["garble_errors"], [])
            for name in names:
                self.assertNotIn(name, garbled)
                self.assertIn(name, run.map_data["identifiers"])
            self.assertIn(f"[{run.token('lookupKey')}: string]: number;", garbled)
            self.assertIn(f"[{run.token('firstSecret')}: string, {run.token('secondSecret')}?: number,", garbled)

    def test_this_parameter_and_builtin_names_stay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"m.ts": "export function bind(this: Window, string: number): void {}\n"})
            garbled = run.read("m.ts")
            self.assertIn("(this: Window, string: number)", garbled)


class GarbleImportSpecifierTests(unittest.TestCase):
    """R2: baseUrl/paths-style specifiers are project-internal and map to path tokens."""

    FILES: ClassVar[dict[str, str]] = {
        "src/components/Button.tsx": "export const Button = () => null;\n",
        "src/components/Card/index.tsx": "export const Card = () => null;\n",
        "src/app.ts": (
            'import { Button } from "components/Button";\n'
            'import { Card } from "components/Card";\n'
            'import { Card as Card2 } from "components/Card/index";\n'
            'import { Button as Button2 } from "components/Button.tsx";\n'
            'import { useState } from "react";\n'
            'import { parse } from "@scope/pkg";\n'
            'const lazy = () => import("components/Button");\n'
            'const cjs = require("components/Button");\n'
            'jest.mock("components/Button");\n'
            'vi.mock("src/components/Button");\n'
            'export * from "components/Button";\n'
            "console.log(Button, Card, Card2, Button2, useState, parse, lazy, cjs);\n"
        ),
    }

    def test_bare_internal_specifiers_use_path_tokens_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), self.FILES)
            app = run.read("src/app.ts")
            components, button, card = (run.token(name) for name in ("components", "Button", "Card"))
            src = run.token("src")

            self.assertEqual(run.map_data["paths"]["src/components/Button.tsx"], f"{src}/{components}/{button}.tsx")
            for expected in (
                f'from "{components}/{button}";\nimport',
                f'from "{components}/{card}";',
                f'from "{components}/{card}/index";',
                f'from "{components}/{button}.tsx";',
                f'import("{components}/{button}")',
                f'require("{components}/{button}")',
                f'jest.mock("{components}/{button}")',
                f'vi.mock("{src}/{components}/{button}")',
                f'export * from "{components}/{button}"',
            ):
                self.assertIn(expected, app)
            for leaked in ('"components/', "/Button", "/Card"):
                self.assertNotIn(leaked, app)
            # External packages keep their specifiers.
            self.assertIn('from "react"', app)
            self.assertIn('from "@scope/pkg"', app)

    def test_specifier_matching_rules(self) -> None:
        internal = garble.InternalModules([
            "src/components/Button.tsx",
            "packages/shared/utils/index.ts",
            "lib/types.d.ts",
        ])
        for specifier in (
            "components/Button",
            "src/components/Button",
            "components/Button.tsx",
            "components/Button.js",
            "components",
            "components/index",
            "shared/utils",
            "shared/utils/index",
            "utils",
            "packages/shared",
            "lib/types",
            "./anything",
            "@/anything",
        ):
            with self.subTest(specifier=specifier):
                self.assertTrue(internal.is_internal_js_ts_specifier(specifier))
        for specifier in (
            "react",
            "@scope/pkg",
            "node:fs",
            "ponents/Button",
            "mponents",
            "Button/components",
            "src/Button",
            "",
        ):
            with self.subTest(specifier=specifier):
                self.assertFalse(internal.is_internal_js_ts_specifier(specifier))


class GarbleAttributeTests(unittest.TestCase):
    """R3: any ``object.attr = ...`` target defines the attribute name."""

    def test_python_attribute_targets_on_any_object(self) -> None:
        source = (
            "def use(other, items):\n"
            "    other.ledger_secret_attr += 1\n"
            "    other.plain_secret_attr = 0\n"
            "    for obj in items:\n"
            "        obj.new_attr_secret = 2\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"m.py": source})
            garbled = run.read("m.py")
            for name in ("ledger_secret_attr", "plain_secret_attr", "new_attr_secret"):
                self.assertNotIn(name, garbled)

    def test_js_ts_attribute_targets_on_any_object(self) -> None:
        source = (
            "const exportsLike = {};\n"
            "exportsLike.assignedSecretProp = 5;\n"
            "exportsLike.ledgerSecretAttr += 1;\n"
            "module.exports.cjsSecretName = 1;\n"
            "module.exports = exportsLike;\n"
        )
        for name in ("m.js", "m.ts"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                run = garble_files(Path(tmp), {name: source})
                garbled = run.read(name)
                for secret in ("assignedSecretProp", "ledgerSecretAttr", "cjsSecretName"):
                    self.assertNotIn(secret, garbled)
                self.assertIn("module.exports = ", garbled)


class GarbleFormatAndJsxAttributeTests(unittest.TestCase):
    """R4: f-string format specs and ``data-*`` JSX attribute names."""

    def test_format_specifier_text_is_replaced_and_still_parses(self) -> None:
        source = 'x = 1\nw = 2\ny = f"{x:%Y-%m-secretfmt} {x!r:>{w}zzwidth} {x}"\n'
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"m.py": source})
            garbled = run.read("m.py")
            self.assertEqual(run.summary["garble_errors"], [])
            for leaked in ("secretfmt", "%Y", "zzwidth"):
                self.assertNotIn(leaked, garbled)
            self.assertIn(f"{{{run.token('x')}:{run.map_data['strings']['%Y-%m-secretfmt']}}}", garbled)
            self.assertIn("!r:", garbled)
            self.assertIn(f"{{{run.token('w')}}}", garbled)

    def test_data_attribute_suffix_is_tokenised_and_aria_kept(self) -> None:
        source = 'export const view = <div data-customer-ssn="1" data-x aria-customer-note="n" data-="e" />;\n'
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"v.jsx": source})
            garbled = run.read("v.jsx")
            suffix_token = run.map_data["strings"]["customer-ssn"]
            self.assertIn(f"data-{suffix_token}=", garbled)
            self.assertNotIn("customer-ssn", garbled)
            self.assertIn("aria-customer-note=", garbled)
            revealed = garble.reveal_text(garbled, run.map_data)
            self.assertIn("data-customer-ssn=", revealed)


class GarbleJsxIntrinsicTests(unittest.TestCase):
    """R10: lowercase non-member JSX tags are HTML elements, never project names."""

    def test_intrinsic_tags_survive_same_named_project_identifiers(self) -> None:
        source = (
            "const a = 1;\nconst form = 2;\nconst button = 3;\nconst input = 4;\nconst Panel = 5;\n"
            "export const view = <form><a href={a}>{form}</a><button>{button}</button>"
            "<input value={input} /><Panel /></form>;\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"v.jsx": source})
            garbled = run.read("v.jsx")
            self.assertIn("<form>", garbled)
            self.assertIn("</form>", garbled)
            self.assertIn("<a href={", garbled)
            self.assertIn("</a>", garbled)
            self.assertIn("<button>", garbled)
            self.assertIn("<input value={", garbled)
            self.assertIn(f"<{run.token('Panel')} />", garbled)
            self.assertIn(f"{{{run.token('form')}}}", garbled)


class GarbleRobustnessTests(unittest.TestCase):
    """R5: deep ASTs and one failing file must not take the run down."""

    def test_deeply_nested_expression_chain_is_garbled(self) -> None:
        terms = 1500
        sources = {
            "big.py": "total = " + " + ".join(["1"] * terms) + "\n",
            "big.ts": "export const total = " + " + ".join(["1"] * terms) + ";\n",
            "big.rs": "pub fn total() -> i64 { " + " + ".join(["1"] * terms) + " }\n",
            "big.wgsl": "fn total() -> i32 { return " + " + ".join(["1"] * terms) + "; }\n",
        }
        self.assertGreater(terms, sys.getrecursionlimit())
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), sources)
            self.assertEqual(run.summary["garble_errors"], [])
            self.assertEqual(run.exit_code, 0)
            self.assertNotIn("total", run.read("big.py"))
            self.assertEqual(run.read("big.py").count("+ 1"), terms - 1)

    def test_one_failing_file_is_listed_and_the_rest_are_written(self) -> None:
        real_garble_source = garble._garble_source

        def flaky(parsed: garble.ParsedFile, symbols: garble.SymbolTable, internal: garble.InternalModules):
            if parsed.source.rel_path == "boom.py":
                raise RuntimeError("synthetic failure")
            return real_garble_source(parsed, symbols, internal)

        files = {"boom.py": "boom_secret = 1\n", "fine.py": "fine_secret = 2\n"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(garble, "_garble_source", flaky):
            run = garble_files(Path(tmp), files, base_files={"boom.py": "boom_secret = 0\n"})
            self.assertEqual(run.summary["garble_errors"], ["boom.py"])
            self.assertEqual(run.exit_code, 1)
            outputs = output_texts(run.out_dir)
            self.assertEqual(len([name for name in outputs if name.startswith("tree/")]), 1)
            self.assertNotIn("boom_secret", "".join(outputs.values()))
            self.assertNotIn("fine_secret", run.read("fine.py"))
            self.assertNotIn(run.map_data["paths"]["boom.py"], outputs["change.diff"])

    def test_scan_failure_in_one_file_is_isolated(self) -> None:
        files = {"boom.py": "boom_secret = 1\n", "fine.py": "fine_secret = 2\n"}

        def explode(parsed: garble.ParsedFile, internal: garble.InternalModules) -> list[garble.Definition]:
            if parsed.source.rel_path == "boom.py":
                raise RuntimeError("synthetic failure")
            return []

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(garble, "collect_definitions", explode):
            run = garble_files(Path(tmp), files)
            self.assertEqual(run.summary["garble_errors"], ["boom.py"])
            self.assertEqual(run.exit_code, 1)
            written = [name for name in output_texts(run.out_dir) if name.startswith("tree/")]
            self.assertEqual(written, [f"tree/{run.map_data['paths']['fine.py']}"])


class GarbleRevealTests(unittest.TestCase):
    """R9: revealed strings are inserted as written, with newlines shown as ``\\n``."""

    def test_reveal_keeps_backslashes_and_flattens_newlines(self) -> None:
        original = 'C:\\path\\to "quoted"\nsecond\tline \\n literal'
        map_data = {"identifiers": {}, "strings": {original: "s7"}}
        revealed = garble.reveal_text("finding: s7 here", map_data)
        self.assertEqual(revealed, 'finding: C:\\path\\to "quoted"\\nsecond\tline \\n literal here')
        self.assertNotIn("\n", revealed)

    def test_reveal_leaves_unknown_tokens(self) -> None:
        self.assertEqual(garble.reveal_text("s9 v9", {"identifiers": {}, "strings": {}}), "s9 v9")


class GarbleModelTests(unittest.TestCase):
    """R11: derived state stays derived."""

    def test_tree_scan_does_not_store_unsupported_summary(self) -> None:
        fields = {field.name for field in dataclasses.fields(garble.TreeScan)}
        self.assertIn("unsupported_files", fields)
        self.assertNotIn("unsupported", fields)


class GarbleRoundTwoTests(unittest.TestCase):
    """Round-2 review findings: R9 and R14-R17."""

    def test_non_js_stems_are_not_js_specifiers(self) -> None:
        internal = garble.InternalModules(["src/myapp/os.py", "crates/fs/src/lib.rs", "web/utils/index.ts"])
        self.assertFalse(internal.is_internal_js_ts_specifier("os"))
        self.assertFalse(internal.is_internal_js_ts_specifier("fs"))
        self.assertTrue(internal.is_internal_js_ts_specifier("utils"))

    def test_query_hash_and_trailing_slash_do_not_defeat_suffix_match(self) -> None:
        internal = garble.InternalModules(["src/components/SecretButton.tsx"])
        for specifier in (
            "components/SecretButton?raw",
            "components/SecretButton#id",
            "components/SecretButton/",
            "components/SecretButton.tsx?raw",
        ):
            with self.subTest(specifier=specifier):
                self.assertTrue(internal.is_internal_js_ts_specifier(specifier))
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {
                "src/components/SecretButton.tsx": "export const Btn = 1;\n",
                "src/app.ts": 'import { Btn } from "components/SecretButton?raw";\nexport const x = Btn;\n',
            })
            self.assertNotIn("SecretButton", "".join(output_texts(run.out_dir).values()))

    def test_module_exports_property_is_never_renamed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {
                "a.js": "const mock = {};\nmock.exports = { one: 1 };\nmodule.exports = mock;\n",
                "b.js": "const holder = { exports: 2 };\nmodule.exports = holder;\n",
            })
            self.assertIn("module.exports = ", run.read("a.js"))
            self.assertIn("module.exports = ", run.read("b.js"))

    def test_data_attribute_prefix_is_case_insensitive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {
                "c.tsx": 'export const C = () => <div DATA-zqxsecret="1" data-zqxother="2" />;\n',
            })
            text = run.read("c.tsx")
            self.assertNotIn("zqxsecret", text)
            self.assertNotIn("zqxother", text)
            self.assertIn("DATA-", text)

    def test_reveal_flattens_every_line_break(self) -> None:
        map_data = {"identifiers": {}, "strings": {"alpha\r\nbeta\rgamma delta\n": "s1"}}
        revealed = garble.reveal_text("f.py:1 s1 end", map_data)
        self.assertEqual(revealed.splitlines(), [revealed])
        self.assertEqual(revealed, "f.py:1 alpha\\nbeta\\ngamma\\ndelta\\n end")


def zqx_secrets(text: str) -> list[str]:
    """Return every distinct marker-carrying word in ``text``."""
    return sorted(set(re.findall(r"[A-Za-z0-9_]*[Zz]qx[A-Za-z0-9_]*", text)))


class GarbleWgslTests(unittest.TestCase):
    """WGSL shaders garble like the other supported languages."""

    def test_wgsl_is_supported_and_not_reported_unsupported(self) -> None:
        self.assertEqual(garble.SUPPORTED_EXTENSIONS[".wgsl"], "wgsl")
        self.assertNotIn(".wgsl", garble.UNSUPPORTED_EXTENSIONS)
        self.assertFalse(garble.get_parser("wgsl").parse(LEAK_WGSL.encode("utf-8")).root_node.has_error)
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"shaders/Blur.WGSL": LEAK_WGSL})
            self.assertEqual(run.summary["supported"], {"wgsl": 1})
            self.assertEqual(run.summary["unsupported"], {})
            self.assertEqual(run.summary["unsupported_changed"], {})
            self.assertEqual(run.exit_code, 0)

    def test_definitions_are_collected_by_category(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"s.wgsl": LEAK_WGSL})
            idents = run.map_data["identifiers"]
            for name in ("zqx_helper", "zqx_vs", "zqx_fs", "zqx_cs"):
                self.assertTrue(idents[name].startswith("f"), name)
            for name in ("ZqxVertexOut", "ZqxPalette"):
                self.assertTrue(idents[name].startswith("t"), name)
            for name in ("zqx_clip", "zqx_block", "zqx_camera", "zqx_buffer", "zqx_i", "zqx_out_ptr", "zqx_gid"):
                self.assertTrue(idents[name].startswith("v"), name)

    def test_builtins_attributes_and_swizzles_stay_readable(self) -> None:
        files = {
            "s.wgsl": LEAK_WGSL,
            "imm.wgsl": (
                "requires immediate_address_space, texel_buffers;\n"
                "enable subgroups_f16;\n"
                "var<immediate> zqx_imm: vec4<f32>;\n"
                "var<push_constant> zqx_pc: vec4<f32>;\n"
                "@group(0) @binding(1) var zqx_tb: texel_buffer<rgba8unorm, read>;\n"
                "@vertex fn zqx_view(@builtin(view_index) zqx_vi: u32) -> @builtin(position) vec4<f32> { return vec4<f32>(0.0); }\n"
            ),
            # Same-named project definitions in other languages must not rename WGSL built-ins.
            "clash.py": (
                "def textureSample(): pass\n"
                "xy = 1\nr = 2\nimmediate = 3\npush_constant = 4\n"
                "texel_buffer = 5\nimmediate_address_space = 6\nview_index = 7\nsubgroups_f16 = 8\n"
            ),
            "clash.js": "function arrayLength() {}\nexport const select = 1;\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), files)
            self.assertEqual(run.summary["garble_errors"], [])
            text = run.read("s.wgsl")
            for kept in (
                "@builtin(position)",
                "@location(0)",
                "@id(0) override",
                "@group(0) @binding(0) var<uniform>",
                "var<storage, read_write>",
                "var<private>",
                "var<workgroup>",
                "vec4<f32>",
                "mat4x4<f32>",
                "texture_2d<f32>",
                ": sampler;",
                "ptr<function, f32>",
                "@builtin(vertex_index)",
                "@builtin(global_invocation_id)",
                "@vertex",
                "@fragment",
                "@compute @workgroup_size(8, 8, 1)",
                "max(",
                "textureSample(",
                "arrayLength(&",
                "select(1u, 2u,",
                ".xy;",
                ".x]",
                ".y > 0u",
                "[0].r;",
            ):
                self.assertIn(kept, text)
            imm_text = run.read("imm.wgsl")
            self.assertIn("var<immediate>", imm_text)
            self.assertIn("var<push_constant>", imm_text)
            self.assertIn("texel_buffer<rgba8unorm, read>", imm_text)
            self.assertIn("requires immediate_address_space, texel_buffers;", imm_text)
            self.assertIn("enable subgroups_f16;", imm_text)
            self.assertIn("@builtin(view_index)", imm_text)
            for name in (
                "textureSample", "arrayLength", "select", "xy", "r",
                "immediate", "push_constant", "texel_buffer",
                "immediate_address_space", "view_index", "subgroups_f16",
            ):
                self.assertNotIn(name, run.map_data["identifiers"])

    def test_swizzle_names_rename_normally_without_wgsl_member_access(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"m.py": "xy = 1\nr = xy\n"})
            self.assertIn("xy", run.map_data["identifiers"])
            self.assertIn("r", run.map_data["identifiers"])

    def test_modern_syntax_is_garbled_without_leaks_despite_parse_errors(self) -> None:
        secrets = zqx_secrets(WGSL_MODERN_SYNTAX)
        self.assertGreater(len(secrets), 10)
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"modern.wgsl": WGSL_MODERN_SYNTAX})
            self.assertEqual(run.summary["parse_errors"], ["modern.wgsl"])
            self.assertEqual(run.summary["garble_errors"], [])
            self.assertEqual(run.exit_code, 0)
            text = run.read("modern.wgsl")
            for secret in secrets:
                self.assertNotIn(secret, text)
            self.assertEqual(WGSL_MODERN_SYNTAX.count("\n"), text.count("\n"))
            self.assertEqual(len(WGSL_MODERN_SYNTAX.splitlines()), len(text.splitlines()))
            for kept in (
                "enable f16;",
                "diagnostic(off, derivative_uniformity);",
                "const_assert ",
                "atomic<u32>",
                "array(1, 2,",
                "frexp(",
                ".x).fract;",
                "atomicAdd(",
                "workgroupBarrier();",
            ):
                self.assertIn(kept, text)
            self.assertTrue(run.token("ZqxVec").startswith("t"))
            self.assertTrue(run.token("zqx_bump").startswith("f"))

    def test_f16_literal_suffix_not_corrupted_when_h_is_defined(self) -> None:
        same_file = (
            "enable f16;\n"
            "const zqx_c1: f16 = 1.0h;\n"
            "const_assert 1.5h > 0.5h;\n"
            "struct ZqxBox { h: f16 }\n"
            "fn zqx_noop(zqx_v: f16) {}\n"
            "fn zqx_half(h: f16, zqx_box1: ZqxBox) -> f16 {\n"
            "    let zqx_a = array(0h, 1.0h, 1.h, .5h, 1e2h, 1E2h, 0x1.fp+3h, 0X1.Fp+3h, 0x1p0h);\n"
            "    zqx_noop(11.0h);\n"
            "    return zqx_c1 + zqx_a[0] + zqx_box1.h * h;\n"
            "}\n"
        )
        cross_base = {
            "shaders/zqx_pass.wgsl": "enable f16;\nconst zqx_gain: f16 = 0.5h;\nfn zqx_f() -> f16 { return zqx_gain; }\n",
            "src/lib.rs": "pub fn compute(h: f32) -> f32 { h * 2.0 }\n",
        }
        cross_cand = {
            "shaders/zqx_pass.wgsl": "enable f16;\nconst zqx_gain: f16 = 0.75h;\nfn zqx_f() -> f16 { return zqx_gain; }\n",
            "src/lib.rs": "pub fn compute(h: f32) -> f32 { h * 2.0 }\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"s.wgsl": same_file})
            self.assertEqual(run.summary["garble_errors"], [])
            self.assertEqual(run.exit_code, 0)
            h_tok = run.token("h")
            box_tok = run.token("zqx_box1")
            text = run.read("s.wgsl")
            for lit in ("0h", "1.0h", "1.5h", "0.5h", "1.h", ".5h", "1e2h", "1E2h", "0x1.fp+3h", "0X1.Fp+3h", "0x1p0h", "11.0h"):
                self.assertIn(lit, text)
            self.assertIn(f"({h_tok}: f16,", text)
            self.assertIn(f"{box_tok}.{h_tok} * {h_tok};", text)
            self.assertNotIn(f"1.0{h_tok}", text)
            self.assertNotIn(f"1.5{h_tok}", text)
            self.assertNotIn(f"11.0{h_tok}", text)
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), cross_cand, base_files=cross_base)
            self.assertEqual(run.summary["garble_errors"], [])
            self.assertEqual(run.exit_code, 0)
            self.assertIn("h", run.map_data["identifiers"])
            diff = (run.out_dir / "change.diff").read_text(encoding="utf-8")
            self.assertIn("= 0.5h;", diff)
            self.assertIn("= 0.75h;", diff)
            revealed = garble.reveal_text(diff, run.map_data)
            self.assertIn("const zqx_gain: f16 = 0.5h;", revealed)
            self.assertIn("const zqx_gain: f16 = 0.75h;", revealed)

    def test_switch_case_selectors_are_not_definitions(self) -> None:
        source = (
            "fn zqx_pick(zqx_k: u32) -> u32 {\n"
            "    const zqx_local = 1;\n"
            "    switch zqx_k {\n"
            "        case EXT_CONST: { let zqx_inner: u32 = 1u; return zqx_inner; }\n"
            "        case EXT_A, EXT_B: { return 2u; }\n"
            "        case EXT_C { return 4u; }\n"
            "        case bevy_pbr::flags::EXTERNAL_FLAG: @diagnostic(off, derivative_uniformity) { return 3u; }\n"
            "        case bevy_pbr::SINGLE_EXT: @diagnostic(off, derivative_uniformity) { return 5u; }\n"
            "        case bevy_pbr::EXT_D, EXT_E: @diagnostic(off, derivative_uniformity) { return 6u; }\n"
            "        default: { return 0u; }\n"
            "    }\n"
            "}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"s.wgsl": source})
            self.assertEqual(run.summary["garble_errors"], [])
            for ext in (
                "EXT_CONST", "EXT_A", "EXT_B", "EXT_C", "EXT_D", "EXT_E",
                "bevy_pbr", "flags", "EXTERNAL_FLAG", "SINGLE_EXT",
            ):
                self.assertNotIn(ext, run.map_data["identifiers"])
            self.assertIn("zqx_inner", run.map_data["identifiers"])
            text = run.read("s.wgsl")
            self.assertIn("case EXT_CONST:", text)
            self.assertIn("case EXT_A, EXT_B:", text)
            self.assertIn("case EXT_C {", text)
            self.assertIn("case bevy_pbr::flags::EXTERNAL_FLAG:", text)
            self.assertIn("case bevy_pbr::SINGLE_EXT:", text)
            self.assertIn("case bevy_pbr::EXT_D, EXT_E:", text)

    def test_path_qualified_names_and_bevy_directives(self) -> None:
        files = {
            "lib.wgsl": (
                "#define_import_path zqx_crate::zqx_mod\n"
                "fn zqx_helper() -> f32 { return 1.0; }\n"
            ),
            "zqx-shaders/zqx-blur-pass.wgsl": "fn zqx_blur() -> f32 { return 1.0; }\n",
            "b.wgsl": (
                "#import bevy_pbr::mesh_functions as zqx_mesh_alias\n"
                "#ifdef SOME_FLAG\n"
                "#import bevy_pbr::{\n"
                "    pbr_functions as zqx_pbr_fn,\n"
                "    forward_io::VertexOutput as ZqxVOut,\n"
                "}\n"
                "#import bevy_pbr::utils::{foo, bar as zqx_bar_alias, baz as zqx_baz_alias}\n"
                "#endif\n"
                "#import zqx_crate::zqx_mod::zqx_helper\n"
                '#import "zqx-shaders/zqx-blur-pass.wgsl"\n'
                '#import "./zqx-blur-pass.wgsl" as zqx_rel\n'
                '#import "bevy_pbr/ext_shader.wgsl"\n'
                "fn zqx_shade(zqx_in: ZqxVOut) -> f32 {\n"
                "    let w = bevy_pbr::mesh_functions::get_model(0u);\n"
                "    return w + zqx_mesh_alias::get_pos() + zqx_pbr_fn::run(zqx_in)\n"
                "        + zqx_bar_alias() + zqx_baz_alias() + zqx_helper() + zqx_rel::zqx_blur();\n"
                "}\n"
            ),
            "host.py": "wgsl = 'shader'\n",
        }
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), files)
            self.assertEqual(run.summary["garble_errors"], [])
            self.assertEqual(run.exit_code, 0)
            for name in ("bevy_pbr", "mesh_functions", "get_model", "pbr_functions", "forward_io", "VertexOutput", "utils", "foo", "bar", "baz", "get_pos", "run"):
                self.assertNotIn(name, run.map_data["identifiers"])
            for local in (
                "zqx_mesh_alias", "zqx_pbr_fn", "ZqxVOut", "zqx_bar_alias", "zqx_baz_alias",
                "zqx_rel", "zqx_crate", "zqx_mod", "zqx_helper",
            ):
                self.assertIn(local, run.map_data["identifiers"])
            b_text = run.read("b.wgsl")
            lib_text = run.read("lib.wgsl")
            self.assertIn("bevy_pbr::mesh_functions::get_model(0u)", b_text)
            self.assertIn(f"as {run.token('zqx_mesh_alias')}", b_text)
            self.assertIn(f"{run.token('zqx_mesh_alias')}::get_pos()", b_text)
            self.assertIn(f"pbr_functions as {run.token('zqx_pbr_fn')}", b_text)
            self.assertIn(f"VertexOutput as {run.token('ZqxVOut')}", b_text)
            self.assertIn(f"bar as {run.token('zqx_bar_alias')}, baz as {run.token('zqx_baz_alias')}", b_text)
            path_tok = f"{run.token('zqx_crate')}::{run.token('zqx_mod')}"
            self.assertIn(f"#define_import_path {path_tok}", lib_text)
            self.assertIn(f"#import {path_tok}::{run.token('zqx_helper')}", b_text)
            self.assertIn(f'#import "{run.token("zqx-shaders")}/{run.token("zqx-blur-pass")}.wgsl"', b_text)
            self.assertIn(f'#import "./{run.token("zqx-blur-pass")}.wgsl" as {run.token("zqx_rel")}', b_text)
            self.assertIn('#import "bevy_pbr/ext_shader.wgsl"', b_text)
            self.assertEqual(zqx_secrets(b_text), [])
            self.assertEqual(zqx_secrets(lib_text), [])

    def test_embedded_scheme_quoted_imports_and_malformed_define_import_path(self) -> None:
        files = {
            "zqx_dir/zqx_mod.wgsl": (
                "fn zqx_helper() -> f32 { return 1.0; }\n"
                "fn zqx_beta() -> f32 { return 2.0; }\n"
            ),
            "shaders/filter/zqx_pass.WGSL": "fn zqx_pass_fn() -> f32 { return 1.0; }\n",
            "shaders/position/zqx_other.wgsl": "fn zqx_other_fn() -> f32 { return 2.0; }\n",
            "shaders/main.wgsl": (
                '// #import "zqx_dir/zqx_mod.wgsl" as zqx_commented\n'
                '#import "embedded://zqx_dir/zqx_mod.wgsl" as zqx_local_alias // zqx_tail_comment\n'
                '#import "embedded://zqx_dir/zqx_mod.wgsl"::zqx_helper\n'
                '#import "embedded://zqx_dir/zqx_mod.wgsl"::{zqx_beta as zqx_b}\n'
                '#import "embedded://zqx_dir/zqx_mod.wgsl" /* zqx_inline_secret */ as zqx_inline_alias\n'
                '#import "embedded://zqx_dir/zqx_mod.wgsl" as/*zqx_spaceless*/zqx_spaceless_alias\n'
                '#import "embedded://zqx_dir/zqx_mod.wgsl"::{zqx_helper/*zqx_c1*/as/*zqx_c2*/zqx_compact}//zqx_c3\n'
                '#import "embedded://zqx_dir/zqx_mod.wgsl" as zqx_multi_alias /* zqx_block1\n'
                'fn ext_lib_fn() -> f32 { return clamp(0.0, 0.0, 1.0); }\n'
                '// zqx_block2 */ fn zqx_after_comment() -> f32 { return zqx_multi_alias::zqx_helper(); }\n'
                '#import "embedded://bevy_pbr/pbr.wgsl" as zqx_pbr_alias\n'
                '#import "embedded://bevy_pbr/pbr.wgsl"::{v1 as zqx_v1_alias}\n'
                '#import "embedded://bevy_pbr/v1/f1/s1.wgsl"\n'
                '#import "shaders/filter/zqx_pass.WGSL" as zqx_p\n'
                '#import "shaders/position/zqx_other.wgsl"\n'
                '#import "../missing_zqx_asset.wgsl"\n'
                "@vertex fn zqx_vs() -> @builtin(position) vec4f {\n"
                "    return vec4f(zqx_local_alias::zqx_helper() + zqx_helper() + zqx_b()\n"
                "        + zqx_inline_alias::zqx_helper() + zqx_spaceless_alias::zqx_helper() + zqx_compact()\n"
                "        + zqx_after_comment() + zqx_pbr_alias::pbr() + zqx_v1_alias() + zqx_p::zqx_pass_fn());\n"
                "}\n"
            ),
            "lib.rs": "pub fn zqx_call_ext() { external_crate::embedded::load(); }\n",
            "src/position/zqx_ts_helper.ts": "export function zqxMakePos() { return 1; }\n",
            "src/zqx_app.ts": 'import { zqxMakePos } from "./position/zqx_ts_helper";\nexport const zqxOut = zqxMakePos();\n',
            "quoted_only.wgsl": (
                '#import "bevy_pbr/clamp/helper.wgsl"\n'
                "fn zqx_q() -> f32 { return 0.0; }\n"
            ),
            "host.py": (
                "import thirdparty\n"
                "def clamp(v):\n"
                '    zqx_msg = "hello secret"\n'
                "    return thirdparty.ext_lib_fn(v, zqx_msg)\n"
            ),
        }
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), files)
            self.assertEqual(run.exit_code, 0)
            self.assertEqual(run.summary["garble_errors"], [])
            # ``embedded`` inside quoted import and ``ext_lib_fn`` inside multiline comment stay external.
            self.assertNotIn("embedded", run.map_data["identifiers"])
            self.assertNotIn("ext_lib_fn", run.map_data["identifiers"])
            self.assertIn("external_crate::embedded::load();", run.read("lib.rs"))
            self.assertIn("thirdparty.ext_lib_fn(", run.read("host.py"))
            # ``clamp`` inside a quoted import or multiline comment must not suppress Python renaming.
            self.assertIn("clamp", run.map_data["identifiers"])
            # External ``v1``/``f1``/``s1`` on ``embedded://`` paths/tails enter kept_names so reveal never collides.
            for reserved in ("v1", "f1", "s1"):
                self.assertNotIn(reserved, run.map_data["identifiers"].values())
                self.assertNotIn(reserved, run.map_data["strings"].values())
            main_text = run.read("shaders/main.wgsl")
            self.assertEqual(zqx_secrets(main_text), [])
            # Scheme-prefixed internal & external quoted imports, item lists, spaceless/multiline comments.
            emb_mod = f'embedded://{run.token("zqx_dir")}/{run.token("zqx_mod")}.wgsl'
            self.assertIn(f'#import "{emb_mod}" as {run.token("zqx_local_alias")}', main_text)
            self.assertIn(f'#import "{emb_mod}"::{run.token("zqx_helper")}', main_text)
            self.assertIn(f'#import "{emb_mod}"::{{{run.token("zqx_beta")} as {run.token("zqx_b")}}}', main_text)
            self.assertIn(f'#import "{emb_mod}"   as {run.token("zqx_inline_alias")}', main_text)
            self.assertIn(f'#import "{emb_mod}" as {run.token("zqx_spaceless_alias")}', main_text)
            self.assertIn(f'#import "{emb_mod}"::{{{run.token("zqx_helper")} as {run.token("zqx_compact")}}}', main_text)
            self.assertIn(f'#import "{emb_mod}" as {run.token("zqx_multi_alias")}', main_text)
            self.assertIn(f'fn {run.token("zqx_after_comment")}()', main_text)
            self.assertIn(f'#import "embedded://bevy_pbr/pbr.wgsl" as {run.token("zqx_pbr_alias")}', main_text)
            self.assertIn(f'#import "embedded://bevy_pbr/pbr.wgsl"::{{v1 as {run.token("zqx_v1_alias")}}}', main_text)
            self.assertIn('#import "embedded://bevy_pbr/v1/f1/s1.wgsl"', main_text)
            revealed_main = garble.reveal_text(main_text, run.map_data)
            self.assertIn('#import "embedded://bevy_pbr/pbr.wgsl"::{v1 as zqx_v1_alias}', revealed_main)
            self.assertIn('#import "embedded://bevy_pbr/v1/f1/s1.wgsl"', revealed_main)
            self.assertIn('#import "embedded://zqx_dir/zqx_mod.wgsl" as zqx_spaceless_alias', revealed_main)
            self.assertIn('#import "embedded://zqx_dir/zqx_mod.wgsl"::{zqx_helper as zqx_compact}', revealed_main)
            # Quoted internal imports with NEVER_RENAME / language_required dirs match paths_map.
            self.assertIn(f'#import "{run.map_data["paths"]["shaders/filter/zqx_pass.WGSL"]}" as {run.token("zqx_p")}', main_text)
            self.assertIn(f'#import "{run.map_data["paths"]["shaders/position/zqx_other.wgsl"]}"', main_text)
            # Sibling TS imports through a WGSL language_required dir stay aligned with paths_map.
            self.assertIn(f'from "./position/{run.token("zqx_ts_helper")}"', run.read("src/zqx_app.ts"))
            # Missing relative import falls back to string token without leaking.
            self.assertIn(f'#import "{run.map_data["strings"]["../missing_zqx_asset.wgsl"]}"', main_text)

        # Malformed #define_import_path must not bleed across lines or eat following declarations.
        malformed_lines = (
            "#define_import_path zqx_a::\n"
            "const_assert EXT_X > 0;\n"
            "#define_import_path zqx_b::zqx_c alias ZqxT = f32;\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            run = garble_files(Path(tmp), {"m.wgsl": malformed_lines})
            self.assertNotIn("EXT_X", run.map_data["identifiers"])
            for seg in ("zqx_a", "zqx_b", "zqx_c"):
                self.assertIn(seg, run.map_data["identifiers"])
            self.assertTrue(run.token("ZqxT").startswith("t"))

    def test_wgsl_specifier_matching_rules(self) -> None:
        internal = garble.InternalModules([
            "shaders/post/blur.wgsl",
            "shaders/filter/pass.WGSL",
            "src/app.py",
        ])
        for spec in (
            "./blur.wgsl",
            "../post/blur.wgsl",
            "/shaders/post/blur.wgsl",
            "shaders/post/blur.wgsl",
            "post/blur.wgsl",
            "blur.wgsl",
            "shaders/filter/pass.WGSL",
            "embedded://shaders/post/blur.wgsl",
            "embedded://post/blur.wgsl",
        ):
            self.assertTrue(internal.is_internal_wgsl_specifier(spec), spec)
        for spec in (
            "",
            "embedded://",
            "bevy_pbr/pbr.wgsl",
            "embedded://bevy_pbr/pbr.wgsl",
            "lur.wgsl",
            "src/app.py",
        ):
            self.assertFalse(internal.is_internal_wgsl_specifier(spec), spec)

    def test_wgsl_diff_reveal_determinism_and_cli_file_issues(self) -> None:
        base_files = {
            "shaders/zqx_modern.wgsl": WGSL_MODERN_SYNTAX,
            "shaders/zqx_unchanged.wgsl": "const zqx_stay: f32 = 1.0;\n",
            "shaders/zqx_old.wgsl": "fn zqx_removed() -> f32 { return 1.0; }\n",
            "shaders/zqx_shared.wgsl": "struct ZqxUniforms { zqx_exposure: f32 }\n",
            "src/zqx_host.rs": "pub struct ZqxUniforms { pub zqx_exposure: f32 }\n",
            "shaders/zqx_legacy.glsl": "void main() {}\n",
        }
        cand_files = {
            "shaders/zqx_modern.wgsl": WGSL_MODERN_SYNTAX.replace(
                "const zqx_local = 3;",
                "const zqx_local = 4;",
            ),
            "shaders/zqx_unchanged.wgsl": "const zqx_stay: f32 = 1.0;\n",
            "shaders/zqx_shared.wgsl": "struct ZqxUniforms { zqx_exposure: f32, zqx_gamma: f32 }\n",
            "src/zqx_host.rs": "pub struct ZqxUniforms { pub zqx_exposure: f32, pub zqx_gamma: f32 }\n",
            "shaders/zqx_added.wgsl": "requires sized_binding_array;\nfn zqx_new(zqx_v: vec3f) -> mat4x4f { return mat4x4f(); }\n",
            "shaders/zqx_legacy.glsl": "void main() { int x = 1; }\n",
        }
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            run1 = garble_files(Path(tmp1), cand_files, base_files=base_files)
            run2 = garble_files(Path(tmp2), cand_files, base_files=base_files)
            self.assertEqual(run1.exit_code, 0)
            self.assertEqual(
                run1.summary["parse_errors"],
                ["shaders/zqx_added.wgsl", "shaders/zqx_modern.wgsl", "shaders/zqx_unchanged.wgsl"],
            )
            self.assertEqual(run1.summary["garble_errors"], [])
            self.assertEqual(run1.summary["unsupported_changed"], {"GLSL": {"extensions": [".glsl"], "files": 1}})
            self.assertEqual(output_texts(run1.out_dir), output_texts(run2.out_dir))
            self.assertEqual(run1.map_data, run2.map_data)
            self.assertEqual(run1.summary, run2.summary)
            # Shared Rust + WGSL symbols receive identical tokens across both files.
            self.assertIn(f"struct {run1.token('ZqxUniforms')}", run1.read("shaders/zqx_shared.wgsl"))
            self.assertIn(f"pub struct {run1.token('ZqxUniforms')}", run1.read("src/zqx_host.rs"))
            self.assertIn(run1.token("zqx_gamma"), run1.read("shaders/zqx_shared.wgsl"))
            self.assertIn(run1.token("zqx_gamma"), run1.read("src/zqx_host.rs"))
            diff = (run1.out_dir / "change.diff").read_text(encoding="utf-8")
            self.assertNotIn(run1.token("zqx_unchanged"), diff)
            self.assertIn(f"const {run1.token('zqx_local')} = 3;", diff)
            self.assertIn(f"const {run1.token('zqx_local')} = 4;", diff)
            self.assertIn(f"fn {run1.token('zqx_removed')}()", diff)
            self.assertIn(f"fn {run1.token('zqx_new')}(", diff)
            self.assertIn("requires sized_binding_array;", diff)
            self.assertEqual(zqx_secrets(diff), [])
            revealed = garble.reveal_text(diff, run1.map_data)
            self.assertIn("shaders/zqx_modern.wgsl", revealed)
            self.assertIn("shaders/zqx_old.wgsl", revealed)
            self.assertIn("shaders/zqx_added.wgsl", revealed)
            self.assertIn("shaders/zqx_shared.wgsl", revealed)
            self.assertIn("src/zqx_host.rs", revealed)
            self.assertIn("const zqx_local = 4;", revealed)
            self.assertIn("fn zqx_removed()", revealed)
            self.assertIn("fn zqx_new(", revealed)
            allocated_tokens = set(run1.map_data["identifiers"].values()) | set(run1.map_data["strings"].values())
            remaining_tokens = set(garble.TOKEN_RE.findall(revealed)) & allocated_tokens
            self.assertEqual(remaining_tokens, set())

            # CLI end-to-end: --file-issues files only GLSL (never WGSL), and reveal CLI works.
            root = Path(tmp1) / "cli"
            script = script_copy_with_origin(root, "https://github.com/example/repo.git")
            base_repo = init_git_repo(root / "base", base_files)
            cand_repo = init_git_repo(root / "cand", cand_files)
            out_dir = root / "out"
            map_path = root / "map.json"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            log_file = root / "gh.log"
            write_fake_gh(bin_dir, log_file, [], "https://github.com/example/repo/issues/999")
            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
            proc = run_cli(
                [
                    "garble",
                    "--base", str(base_repo),
                    "--candidate", str(cand_repo),
                    "--out", str(out_dir),
                    "--map", str(map_path),
                    "--file-issues",
                ],
                env=env,
                script=script,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            summary = json.loads(proc.stdout)
            self.assertEqual(summary["supported"], {"rust": 1, "wgsl": 4})
            self.assertEqual(summary["unsupported_changed"], {"GLSL": {"extensions": [".glsl"], "files": 1}})
            self.assertEqual(
                summary["issues"],
                [{"language": "GLSL", "action": "created", "url": "https://github.com/example/repo/issues/999"}],
            )
            self.assertEqual(len(gh_calls(log_file)), 2)
            rev_out = root / "revealed.diff"
            rev = run_cli(["reveal", "--map", str(map_path), "--in", str(out_dir / "change.diff"), "--out", str(rev_out)])
            self.assertEqual(rev.returncode, 0, rev.stderr)
            rev_text = rev_out.read_text(encoding="utf-8")
            self.assertIn("shaders/zqx_modern.wgsl", rev_text)
            self.assertIn("const zqx_local = 4;", rev_text)

    def test_token_kind_change_is_a_garble_error_despite_parse_errors(self) -> None:
        source = garble.SourceFile("modern.wgsl", "wgsl", WGSL_MODERN_SYNTAX.encode("utf-8"))
        tree = garble.get_parser("wgsl").parse(source.content)
        parsed = garble.ParsedFile(source=source, tree=tree, had_parse_error=tree.root_node.has_error)
        self.assertTrue(parsed.had_parse_error)
        internal = garble.InternalModules([source.rel_path])
        for replacement, broken in (("v1", False), ("loop", True)):
            with self.subTest(replacement=replacement):
                symbols = garble.SymbolTable(set())
                symbols.identifiers["zqx_n"] = replacement
                garbled, has_error = garble._garble_source(parsed, symbols, internal)
                self.assertIn(f"{replacement}--;".encode(), garbled)
                self.assertEqual(has_error, broken)
        # End-to-end: a WGSL identifier reparse failure returns exit 1 and omits the file from change.diff.
        real_garble = garble._garble_source

        def force_keyword_token(p: garble.ParsedFile, syms: garble.SymbolTable, mod: garble.InternalModules):
            if p.source.rel_path == "modern.wgsl":
                syms.identifiers["zqx_n"] = "loop"
            return real_garble(p, syms, mod)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(garble, "_garble_source", side_effect=force_keyword_token):
            run = garble_files(
                Path(tmp),
                {"modern.wgsl": WGSL_MODERN_SYNTAX, "ok.wgsl": "fn zqx_ok() -> f32 { return 1.0; }\n"},
                base_files={"modern.wgsl": WGSL_MODERN_SYNTAX.replace("const zqx_local = 3;", "const zqx_local = 4;")},
            )
            self.assertEqual(run.exit_code, 1)
            self.assertEqual(run.summary["garble_errors"], ["modern.wgsl"])
            diff = (run.out_dir / "change.diff").read_text(encoding="utf-8")
            self.assertNotIn(f"{run.token('modern')}.wgsl", diff)
            self.assertIn(run.token("zqx_ok"), diff)

    def test_tokens_never_spell_reserved_type_names(self) -> None:
        count = 70
        wgsl = "".join(f"fn shade_{i}() -> f32 {{ return 1.0; }}\n" for i in range(count))
        rust = "".join(f"pub fn op_{i}() -> f32 {{ 1.0 }}\n" for i in range(count))
        for name, source in (("many.wgsl", wgsl), ("many.rs", rust)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                run = garble_files(Path(tmp), {name: source})
                tokens = set(run.map_data["identifiers"].values())
                self.assertEqual(len(tokens), count + 1)
                self.assertTrue({"f16", "f32", "f64"}.isdisjoint(tokens))
                self.assertEqual(run.summary["garble_errors"], [])
                language = garble.SUPPORTED_EXTENSIONS[Path(name).suffix]
                tree = garble.get_parser(language).parse(run.read(name).encode("utf-8"))
                self.assertFalse(tree.root_node.has_error)


if __name__ == "__main__":
    unittest.main()
