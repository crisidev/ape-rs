#!/usr/bin/env python3
"""Post-link rewriter: fix x86_64 local-exec TLS accesses in cosmo APE binaries.

rustc emits local-exec TLS as `mov %fs:<tpoff>, ...` (absolute) or as
register-relative accesses like `mov %fs:0x10(%r14), ...` after CSE'ing the
tpoff into a register.  Cosmopolitan on Windows never points %fs at its
thread information block (fs base stays 0), so every such access faults near
address 0.  This tool rewrites them, after the final link, into calls to
generated thunks that go through Cosmopolitan's own TLS idiom:

    mov %gs:0x30, %scratch     ; morphable TIB pointer (gs:0x30 is a
                                ; self-pointer on Windows/TEB and morphs to
                                ; %fs:0x30 elsewhere, like libcosmo's own
                                ; __get_tls_privileged)

Site discovery uses the toolchain's own objdump (`x86_64-linux-cosmo-objdump`
next to the gcc driver, or `objdump` on PATH) as an instruction-exact oracle:
every `%fs:` instruction it reports is a candidate, so byte-pattern scanning
can never misfire on immediates or displacements.  Candidates are then split:

  * absolute sites (`%fs:disp32`, disp < 0): patched in place with
    `nop*; call thunk` (>= 5 bytes) — thunk redoes the access against
    [TIB+disp32].

  * register-relative sites: the tpoff was materialized by a preceding
    `mov $tpoff, %reg`.  If that materialization's register feeds only
    %fs: uses before its next definition (alias-aware linear check), the
    MATERIALIZATION itself is rewritten instead — one thunk fixes every
    use of that constant, including 4-byte uses a `call` could never
    fit into.  The thunk branches on cosmo's `__hostos` (_HOSTWINDOWS|
    _HOSTMETAL): on Windows it yields %reg = TIB+tpoff (so the untouched
    `%fs:disp(%reg)` computes [TIB+tpoff+disp] against fs base 0), elsewhere
    it re-executes the original materialization value (encoded as
    push-imm32/pop so the thunk's own bytes can never be mistaken for a
    materialization by the pass-2 rescan).  A `testb $6, __hostos(%rip)`
    with a relocation needs no symbols in the output, so stripped binaries
    (starship) work.  pushf/popf + push/pop %r10 keep flags and registers
    intact.

  * register-relative sites whose materialization is CSE'd with non-TLS
    arithmetic are patched at the use site instead when they are >= 5
    bytes.  Anything smaller and unsafe is reported and left alone.

Thunk addresses are recovered from the relink's `-Map` output first (works
under --strip-all), falling back to the symbol table.

The rewriter runs only for the x86_64 cosmo target: aarch64 Cosmopolitan
keeps %x28 pointing at its TCB on every supported host, so no fix is needed.

Set APE_TLS_FIX=0 to skip the rewrite when debugging.
"""

import bisect
import os
import re
import struct
import subprocess
import sys

SHF_EXECINSTR = 0x4
SHT_SYMTAB = 2
SHT_NOBITS = 8

_CANON = {
    "eax": "rax", "ebx": "rbx", "ecx": "rcx", "edx": "rdx",
    "esi": "rsi", "edi": "rdi", "ebp": "rbp", "esp": "rsp",
    "r8d": "r8", "r9d": "r9", "r10d": "r10", "r11d": "r11",
    "r12d": "r12", "r13d": "r13", "r14d": "r14", "r15d": "r15",
    "al": "rax", "bl": "rbx", "cl": "rcx", "dl": "rdx",
    "sil": "rsi", "dil": "rdi", "bpl": "rbp", "spl": "rsp",
    "r8b": "r8", "r9b": "r9", "r10b": "r10", "r11b": "r11",
    "r12b": "r12", "r13b": "r13", "r14b": "r14", "r15b": "r15",
    "ax": "rax", "bx": "rbx", "cx": "rcx", "dx": "rdx",
    "ah": "rax", "bh": "rbx", "ch": "rcx", "dh": "rdx",
}

_REG_NUM = {
    "rax": 0, "rcx": 1, "rdx": 2, "rbx": 3, "rsp": 4, "rbp": 5,
    "rsi": 6, "rdi": 7, "r8": 8, "r9": 9, "r10": 10, "r11": 11,
    "r12": 12, "r13": 13, "r14": 14, "r15": 15,
}

_NEG_MOV_RE = re.compile(
    r"(mov|movabs)\s+\$(-?0x[0-9a-f]+|-?[0-9]+),%([a-z0-9]+)\s*$"
)

# _HOSTWINDOWS|_HOSTMETAL from cosmocc's libc/dce.h: fs base is not the TIB.
_HOSTOS_WIN_BITS = 0x6

# Registers a SysV call implicitly reads (arguments) or clobbers.  A live
# materialization value in an argument register is consumed by the callee;
# caller-saved registers do not survive the call.
_ARG_REGS = ("rdi", "rsi", "rdx", "rcx", "r8", "r9")
_CALLER_SAVED = ("rax", "rcx", "rdx", "rsi", "rdi", "r8", "r9", "r10", "r11")

_MNEM_STRIP_RE = re.compile(r"^(?:lock|rep|repz|repnz|data16|bnd|notrack)\s+")

# Scratch preference for use-site thunks: r10/r11 first (their gs:0x30
# load encodings are the proven morphable forms), then r9/r12-r15 (present
# in libcosmo's morph table), then the remaining call-clobbered regs.
_SCRATCH_PREF = (11, 10, 9, 12, 13, 14, 15, 0, 1, 2, 3, 6, 7)

_REG_NAMES = ("rax", "rcx", "rdx", "rbx", "rsp", "rbp", "rsi", "rdi",
              "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15")


def _elf_sections(data):
    if len(data) < 0x40 or data[:4] != b"\x7fELF" or data[4] != 2:
        return []
    e_shoff, = struct.unpack_from("<Q", data, 0x28)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 0x3A)
    if not e_shoff or not e_shnum or e_shentsize < 64:
        return []
    if e_shoff + e_shentsize * e_shnum > len(data):
        return []

    def shdr(i):
        base = e_shoff + i * e_shentsize
        name, typ, flags, addr, off, size = struct.unpack_from(
            "<IIQQQQ", data, base
        )
        return name, typ, flags, addr, off, size

    str_off = shdr(e_shstrndx)[4]

    def name_at(off):
        end = data.index(b"\x00", str_off + off)
        return data[str_off + off : end].decode("ascii", "replace")

    out = []
    for i in range(e_shnum):
        name, typ, flags, addr, off, size = shdr(i)
        out.append(
            (name_at(name), typ, flags, off, size, addr, e_shoff + i * e_shentsize)
        )
    return out


def elf_symbol_vaddr(data, name):
    """Virtual address of a defined symbol in an ELF64 image, or None."""
    name = name.encode("ascii") if not isinstance(name, bytes) else name
    for sec_name, typ, _flags, off, size, _addr, hdr in _elf_sections(data):
        if typ != SHT_SYMTAB or not size:
            continue
        strtab_index = struct.unpack_from("<I", data, hdr + 40)[0]
        strtab = _section_by_index(data, strtab_index)
        entsize = struct.unpack_from("<Q", data, hdr + 56)[0] or 24
        base = off
        for k in range(size // entsize):
            st_name, _info, _other, st_shndx, st_value, _st_size = (
                struct.unpack_from("<IBBHQQ", data, base + k * entsize)
            )
            if st_shndx == 0:
                continue
            end = strtab.index(b"\x00", st_name)
            if strtab[st_name:end] == name:
                return st_value
    return None


def _section_by_index(data, index):
    """Raw bytes of a section given its section-header index."""
    (e_shoff,) = struct.unpack_from("<Q", data, 0x28)
    e_shentsize, e_shnum, _shstrndx = struct.unpack_from("<HHH", data, 0x3A)
    if index >= e_shnum:
        return b""
    base = e_shoff + index * e_shentsize
    _n, _t, _f, _a, off, size = struct.unpack_from("<IIQQQQ", data, base)
    return data[off : off + size]


def _vaddr_to_off(data, vaddr):
    for _name, _typ, flags, off, size, addr, _hdr in _elf_sections(data):
        if (flags & SHF_EXECINSTR) and size and addr <= vaddr < addr + size:
            return off + (vaddr - addr)
    return None


def _find_objdump(gcc):
    """Toolchain objdump next to the gcc driver, else the repo cosmocc tree,
    else `objdump` on PATH."""
    if gcc:
        d = os.path.dirname(gcc)
        base = os.path.basename(gcc)
        if base.endswith("gcc"):
            cand = os.path.join(d, base[:-3] + "objdump")
            if os.path.exists(cand):
                return cand
    here = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        tc = os.path.join(here, "toolchain")
        if os.path.isdir(tc):
            for entry in sorted(os.listdir(tc)):
                if entry.startswith("cosmocc"):
                    cand = os.path.join(
                        tc, entry, "bin", "x86_64-linux-cosmo-objdump"
                    )
                    if os.path.exists(cand):
                        return cand
        up = os.path.dirname(here)
        if up == here:
            break
        here = up
    return "objdump"


def _run_objdump(path, objdump):
    proc = subprocess.run(
        [objdump, "-d", path], capture_output=True, text=True, errors="replace"
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "%s -d %s failed: %s" % (objdump, path, proc.stderr.strip()[:300])
        )
    insns = []
    labels = []

    def _hexbytes(text):
        bs = text.split()
        if not bs:
            return None
        for b in bs:
            if len(b) != 2 or any(c not in "0123456789abcdefABCDEF" for c in b):
                return None
        return bytes(int(b, 16) for b in bs)

    for line in proc.stdout.splitlines():
        m = re.match(r"^[0-9a-f]+ <(.+)>:$", line)
        if m:
            labels.append(m.group(1))
            continue
        parts = line.split("\t")
        if len(parts) >= 3:
            m = re.match(r"\s*([0-9a-f]+):\s*$", parts[0])
            if not m:
                continue
            bs = _hexbytes(parts[1])
            if bs is None:
                continue
            insns.append([int(m.group(1), 16), bs, parts[2].strip()])
            labels.append(labels[-1] if labels else None)
        elif len(parts) == 2 and insns:
            # objdump wraps instructions longer than its byte column (7 for
            # x86-64): continuation lines carry address+bytes but no mnemonic.
            # Merge them, or every 9-byte `mov %fs:disp32` gets a truncated
            # decode and is silently dropped.
            m = re.match(r"\s*([0-9a-f]+):\s*$", parts[0])
            if not m:
                continue
            bs = _hexbytes(parts[1])
            if bs is None:
                continue
            insns[-1][1] += bs
    insns = [tuple(x) for x in insns]
    insns.sort()
    return insns, labels


def _decode_insn(bs):
    """Structural decode of an fs-prefixed instruction from its exact bytes.

    Returns None for anything that is not an fs-relative memory operand we
    understand (leaves %lea alone by caller filter, rejects index-register
    SIBs, %rsp bases and rip-relative forms).
    """
    i = 0
    has_fs = False
    while i < len(bs) and bs[i] in (
        0xF0, 0xF2, 0xF3, 0x26, 0x2E, 0x36, 0x3E, 0x64, 0x65, 0x66, 0x67
    ):
        if bs[i] == 0x64:
            has_fs = True
        if bs[i] in (0x65, 0x67):
            return None  # gs override or 32-bit addressing: not ours
        i += 1
    if not has_fs:
        return None
    # Everything the prefix loop consumed except the fs override itself has
    # to survive the re-encode: 0x66 (operand size) changes the immediate
    # width of c7 from 4 bytes to 2, and dropping it makes the CPU swallow
    # the thunk's trailing `pop r11` as imm32 — ret then jumps to garbage.
    prefixes = bytes(b for b in bs[:i] if b != 0x64)
    rex = 0
    if i < len(bs) and 0x40 <= bs[i] <= 0x4F:
        rex = bs[i]
        i += 1
    if i < len(bs) and bs[i] == 0x0F:
        if i + 1 >= len(bs):
            return None
        ops = bytes((0x0F, bs[i + 1]))
        i += 2
    elif i < len(bs):
        ops = bytes((bs[i],))
        i += 1
    else:
        return None
    if i >= len(bs):
        return None
    modrm = bs[i]
    i += 1
    mod = modrm >> 6
    reg = (modrm >> 3) & 7
    rm = modrm & 7
    if mod == 3:
        return None
    disp = 0
    base_reg = None
    kind = None
    if rm == 4:
        if i >= len(bs):
            return None
        sib = bs[i]
        i += 1
        if mod == 0 and sib == 0x25:
            kind = "abs"
            if i + 4 > len(bs):
                return None
            disp = struct.unpack_from("<i", bs, i)[0]
            i += 4
        else:
            if ((sib >> 3) & 7) != 4:
                return None  # index register: not a local-exec TLS shape
            kind = "base"
            base_reg = (sib & 7) | ((rex & 1) << 3)
            if mod == 1:
                if i + 1 > len(bs):
                    return None
                disp = struct.unpack_from("<b", bs, i)[0]
                i += 1
            elif mod == 2:
                if i + 4 > len(bs):
                    return None
                disp = struct.unpack_from("<i", bs, i)[0]
                i += 4
    elif mod == 0 and rm == 5:
        return None  # rip-relative: not TLS
    else:
        kind = "base"
        base_reg = rm | ((rex & 1) << 3)
        if mod == 1:
            if i + 1 > len(bs):
                return None
            disp = struct.unpack_from("<b", bs, i)[0]
            i += 1
        elif mod == 2:
            if i + 4 > len(bs):
                return None
            disp = struct.unpack_from("<i", bs, i)[0]
            i += 4
    if base_reg == 4:
        return None  # %rsp/%esp: stack, not TLS
    imm = bytes(bs[i:])
    if len(imm) not in (0, 1, 2, 4, 8):
        return None
    return {
        "size": len(bs),
        "rex": rex,
        "ops": ops,
        "prefixes": prefixes,
        "modrm": modrm,
        "disp": disp,
        "imm": imm,
        "kind": kind,
        "base_reg": base_reg,
        "operand_reg": reg | (4 if rex & 0x04 else 0),
        "bytes": bytes(bs),
    }


def _canon(name):
    return _CANON.get(name, name)


def _signed_imm(text):
    m = _NEG_MOV_RE.match(text)
    if not m:
        return None, None
    v = m.group(2)
    if v.startswith(("0x", "-0x")):
        imm = int(v, 16)
        if imm >= 2 ** 63:
            imm -= 2 ** 64
    else:
        imm = int(v)
    return _canon(m.group(3)), imm


def _mat_safe(mats, insns, idx_of, mat_addr):
    """True when every use of the materialized constant is an %fs: use.

    Alias-aware linear walk: pure reg-to-reg mov copies extend the alias
    set, any other read of an aliased register (arithmetic, spill, index,
    call argument...) means rewriting the materialization would corrupt
    that consumer.  A plain redefinition of the last alias ends the walk
    cleanly.  Conservative on ambiguous layouts (fail-closed), since a
    rejected materialization only costs use-site patching.
    """
    reg = mats[mat_addr]["reg"]
    aliases = {reg}
    idx = idx_of[mat_addr]
    for k in range(idx + 1, len(insns)):
        _addr, _bs, text = insns[k]
        mn, _, rest = text.partition(" ")
        operands = [p.strip() for p in rest.split(",")] if rest else []
        reg_tokens = set(_canon(r) for r in re.findall(r"%([a-z0-9]+)", text))
        if not (reg_tokens & aliases):
            continue
        if "%fs:" in text:
            continue  # fixed-site use of the value: exactly what we want
        dest = operands[-1] if operands else ""
        if (
            mn == "mov"
            and len(operands) == 2
            and operands[0].startswith("%")
            and operands[1].startswith("%")
        ):
            src = _canon(operands[0][1:])
            dst = _canon(operands[1][1:])
            if src in aliases and dst not in aliases:
                aliases.add(dst)
                continue
            if src in aliases and dst in aliases:
                continue
            if dst in aliases and src not in aliases:
                aliases.discard(dst)
                if not aliases:
                    return True
                continue
            continue
        if (
            mn in ("xor", "pxor")
            and len(operands) == 2
            and operands[0].startswith("%")
            and operands[0] == operands[1]
        ):
            # Zeroing idiom: the register is redefined to 0 (value's live
            # range ends), it is not a consumer of the tpoff constant.
            dst = _canon(operands[0][1:])
            aliases.discard(dst)
            if not aliases:
                return True
            continue
        read_regs = set()
        for p in operands[:-1]:
            read_regs.update(_canon(r) for r in re.findall(r"%([a-z0-9]+)", p))
        dest_regs = set()
        if dest.startswith("%"):
            dest_regs = set(_canon(r) for r in re.findall(r"%([a-z0-9]+)", dest))
        if not (read_regs & aliases):
            if dest_regs & aliases:
                aliases -= dest_regs
                if not aliases:
                    return True
                continue
            continue
        return False
    return True


def _run_objdump_parse_insn(text):
    """Jump/call/ret shape of an instruction: (targets, indirect, is_call, is_ret)."""
    m = re.match(
        r"\s*(?:(?:lock|rep|repz|repnz|data16|bnd|notrack)\s+)?(j[a-z]+)\s+(\S+)", text
    )
    if m:
        opnd = m.group(2)
        if opnd.startswith("*"):
            return set(), True, False, False
        tm = re.match(r"([0-9a-f]+)\b", opnd)
        if tm:
            return {int(tm.group(1), 16)}, False, False, False
        return set(), True, False, False
    if re.match(r"\s*(?:(?:lock|rep|repz|repnz|data16|bnd|notrack)\s+)?call\s", text):
        return set(), False, True, False
    if re.match(r"\s*(?:(?:rex|lock|rep|repz|repnz|data16|bnd)\S*\s+)*(?:ret|retq|leave)\b", text):
        return set(), False, False, True
    return set(), False, False, False


_REG_TOKEN_RE = re.compile(r"%([a-z0-9]+)")


def _read_write(text):
    """(reads, writes) register sets, AT&T syntax, memory-aware."""
    mn0 = text.split(" ", 1)[0]
    body = text.split(" ", 1)[1].strip() if " " in text else ""
    ops = [o.strip() for o in body.split(",")] if body else []
    reads, writes = set(), set()
    for k, op in enumerate(ops):
        is_mem = "(" in op
        regs = set(_REG_TOKEN_RE.findall(op))
        if is_mem:
            reads |= set(_REG_TOKEN_RE.findall(op[op.find("("):]))
        elif k == len(ops) - 1:
            if (
                mn0.startswith("cmp") or mn0.startswith("test")
                or mn0.startswith("ucomis") or mn0.startswith("comis")
            ):
                reads |= regs
            else:
                writes |= regs
        else:
            reads |= regs
    if mn0 in ("xor", "pxor") and len(ops) == 2 and ops[0] == ops[1]:
        r = set(_canon(x) for x in _REG_TOKEN_RE.findall(ops[0]))
        reads -= r
        writes |= r
    return set(_canon(x) for x in reads), set(_canon(x) for x in writes)


def _split_functions(insns, labels):
    """Function-bounded instruction-index runs [(lo, hi_excl)].

    objdump prints a `<symbol>:` line at the function start and `<symbol+off>:`
    at every intra-function branch target, so splitting at ANY label change
    would shatter one function into pieces and a dataflow walk would silently
    die at each piece boundary (fallthrough into the next run), wrongly
    declaring materializations confined.  A run therefore starts only at a
    label WITHOUT a '+' offset and swallows all offset labels after it.
    """
    out = []
    n = len(insns)
    if not n:
        return out
    start = 0
    start_label = labels[start]
    for i in range(1, n + 1):
        if i == n:
            out.append((start, n))
            break
        lb = labels[i]
        if lb is not None and "+" not in lb and lb != start_label:
            out.append((start, i))
            start = i
            start_label = lb
    return out


def _function_cfg(insns, lo, hi):
    """{insn_idx: [succ_idx]} within the label-bounded run; None = unknown
    (indirect or out-of-run jump: the value may escape)."""
    addrs = {insns[i][0]: i for i in range(lo, hi)}
    succ = {}
    for i in range(lo, hi):
        text = insns[i][2]
        targets, indirect, is_call, is_ret = _run_objdump_parse_insn(text)
        s = None
        if is_ret or text.startswith("ud2") or text.startswith("int3"):
            s = []
        elif indirect:
            s = None
        elif is_call:
            s = [i + 1] if i + 1 < hi else []
        elif targets:
            s = []
            for t in targets:
                if t in addrs:
                    s.append(addrs[t])
                else:
                    s = None
                    break
            if s is not None:
                mn = _MNEM_STRIP_RE.sub("", text.split(" ", 1)[0])
                if mn != "jmp" and i + 1 < hi:
                    s.append(i + 1)
        else:
            s = [i + 1] if i + 1 < hi else []
        succ[i] = s
    return succ


def _mat_safe_cfg(insns, lo, hi, mat_idx, mat_reg):
    """Control-flow-aware confinement check for a materialization.

    Forward dataflow over the label-bounded CFG: the mat value starts live in
    mat_reg and must reach only %fs: memory operands (plus value-preserving
    reg-to-reg copies) before dying (redefinition, clobber, epilogue).  Any
    other read on any reachable path -- including hidden consumers like std's
    `mov %gs:0x30,%rdi; add %r15,%rdi` TLS-address idiom, reachable only via
    backward branches the linear walk never sees -- disqualifies the mat.
    """
    succ = _function_cfg(insns, lo, hi)
    aliases = frozenset((mat_reg,))
    if mat_idx + 1 >= hi:
        return False  # nothing scanned: fail closed
    work = [(mat_idx + 1, aliases)]
    seen = set()
    while work:
        i, al = work.pop()
        if not al or i >= hi:
            continue
        key = (i, al)
        if key in seen:
            continue
        seen.add(key)
        _addr, _bs, text = insns[i]
        sc = succ.get(i)
        if sc is None:
            return False  # indirect / out-of-run jump with live value
        mn0 = _MNEM_STRIP_RE.sub("", text.split(" ", 1)[0])
        if mn0 == "call":
            if al & set(_ARG_REGS):
                return False  # value passed as an argument
            al = al - set(_CALLER_SAVED)
            if not al:
                continue
            for s2 in sc:
                work.append((s2, al))
            continue
        if "%fs:" in text:
            # registers inside the fs memory operand are the fixed use; a
            # register in any OTHER operand (data source or dest) is either a
            # non-fs read (reject) or a redefinition (kill)
            body = text.split(" ", 1)[1] if " " in text else ""
            ops = [o.strip() for o in body.split(",")]
            fs_op = next((o for o in ops if "%fs:" in o), None)
            data_regs = set()
            for o in ops:
                if o is fs_op:
                    continue
                data_regs |= set(_REG_TOKEN_RE.findall(o))
            if set(_canon(x) for x in data_regs) & al:
                return False
            dst = ops[-1] if ops else ""
            if dst.startswith("%") and dst is not fs_op:
                # register destination (a load): the value there is
                # redefined.  A store (`mov %al,%fs:0x3d(%r15)`) has the fs
                # operand as its destination -- its base register (r15) is a
                # READ, the fixed use, and must NOT kill the alias.
                al = al - set(_canon(x) for x in _REG_TOKEN_RE.findall(dst))
            if not al:
                continue
            for s2 in sc:
                work.append((s2, al))
            continue
        reads, writes = _read_write(text)
        if reads & al:
            return False
        al = al - writes
        body = text.split(" ", 1)[1].strip() if " " in text else ""
        ops = [o.strip() for o in body.split(",")] if body else []
        if (
            mn0 == "mov" and len(ops) == 2
            and ops[0].startswith("%") and ops[1].startswith("%")
            and "(" not in body
        ):
            src = _canon(ops[0][1:])
            dst = _canon(ops[1][1:])
            if src in al:
                al = al | {dst}
        if not al:
            continue
        for s2 in sc:
            work.append((s2, al))
    return True


def analyze(elf_path, objdump=None, log=print):
    """Classify fs TLS sites into use-site targets (U), materialization
    targets (M) and unfixable gaps, using objdump as the site oracle."""
    objdump = objdump or _find_objdump(None)
    insns, labels = _run_objdump(elf_path, objdump)
    idx_of = {addr: i for i, (addr, _bs, _t) in enumerate(insns)}

    mats = {}
    for addr, _bs, text in insns:
        reg, imm = _signed_imm(text)
        # A real local-exec tpoff fits a disp32 (the site's own addressing
        # uses disp32, and x86 local-exec tpoffs are bounded by the module's
        # TLS size).  imm64 constants are coincidental negatives -- never
        # materialize them: the thunk cannot encode them (push-imm32/lea
        # disp32) and treating them as tpoffs would corrupt non-TLS code.
        if (
            reg is not None
            and imm is not None
            and imm < 0
            and -0x80000000 <= imm <= 0x7FFFFFFF
        ):
            mats[addr] = {"reg": reg, "imm": imm}
    mat_addrs = sorted(mats)

    with open(elf_path, "rb") as f:
        data = f.read()

    fs_sites = []
    for addr, bs, text in insns:
        if "%fs:" not in text:
            continue
        if text.split(" ", 1)[0] == "lea":
            continue  # lea ignores the segment override
        site = _decode_insn(bs)
        if site is None:
            continue
        site["vaddr"] = addr
        site["file_off"] = _vaddr_to_off(data, addr)
        site["text"] = text
        fs_sites.append(site)

    # Model (Windows): fs base is 0, so a variable lives at TIB+tpoff+disp.
    # A materialization thunk therefore yields the FULL address (TIB+tpoff),
    # which is correct for every consumer: plain fs sites resolve as
    # [0 + full + disp], and std's `mov %fs:0x0,%rdi; add %r15,%rdi`
    # registration idiom resolves as 0 + full.  A confinement check that
    # rejects mats with non-fs consumers is WRONG here: rejecting strands
    # their 4-byte fs sites (too small for a use-site thunk), which then
    # fault writing to [0 + tpoff].  Do not gate mat acceptance on CFG
    # confinement; _mat_safe_cfg is kept for future binary-level analysis.
    func_of = {}
    for lo, hi in _split_functions(insns, labels):
        for i in range(lo, hi):
            func_of[i] = (lo, hi)
    cfg_cache = {}

    def cfg_confined(mat_addr):
        if mat_addr not in cfg_cache:
            mi = idx_of.get(mat_addr)
            bounds = func_of.get(mi) if mi is not None else None
            if mi is None or bounds is None:
                cfg_cache[mat_addr] = False
            else:
                cfg_cache[mat_addr] = _mat_safe_cfg(
                    insns, bounds[0], bounds[1], mi, mats[mat_addr]["reg"]
                )
        return cfg_cache[mat_addr]

    targets_u = []
    targets_m = {}  # mat vaddr -> mat info (with size/bytes)
    targets_i = []  # idiom pairs (fs0 + add matreg) replaced wholesale
    gaps = []
    for s in fs_sites:
        if s["kind"] == "abs":
            # [fs:disp32] with disp != 0 is a variable access: the U-thunk
            # recomputes it as [TIB + disp].  disp == 0 is the TP self-load
            # (`mov %fs:0x0,%reg`), a morphable placeholder cosmo rewrites
            # to `mov %gs:0x30` on Windows (yielding the TIB) -- leave those
            # native unless they are the first half of an idiom pair (below).
            if s["disp"] != 0 and s["size"] >= 5:
                targets_u.append(s)
            elif s["disp"] != 0:
                gaps.append(s)
            continue
        j = bisect.bisect_left(mat_addrs, s["vaddr"])
        mat_addr = mat_addrs[j - 1] if j else None
        base_name = (
            _REG_NAMES[s["base_reg"]]
            if s.get("base_reg") is not None and s["base_reg"] < len(_REG_NAMES)
            else None
        )
        mat_ok = (
            mat_addr is not None
            and base_name is not None
            and mats[mat_addr]["reg"] == base_name
            and mats[mat_addr]["reg"] not in ("rsp", "rbp")
            and _mat_safe(mats, insns, idx_of, mat_addr)
        )
        if mat_ok:
            if mat_addr not in targets_m:
                off = _vaddr_to_off(data, mat_addr)
                mats[mat_addr].update({
                    "vaddr": mat_addr,
                    "file_off": off,
                    "size": 0,
                })
                targets_m[mat_addr] = mats[mat_addr]
            s["mat"] = mat_addr
        elif s["size"] >= 5:
            targets_u.append(s)
        else:
            gaps.append(s)

    # materialization instruction sizes come from the objdump byte lists
    insn_bytes = {addr: bs for addr, bs, _t in insns}
    for mat_addr, mat in targets_m.items():
        mat["size"] = len(insn_bytes[mat_addr])
        mat["bytes"] = insn_bytes[mat_addr]

    # Idiom pairs: `mov %fs:0x0,%rD` (the TP self-load) followed by
    # `add %rX,%rD` where rX's nearest preceding materialization is
    # M-rewritten.  The pair natively yields D = TIB + tpoff (cosmo morphs
    # the fs0 load to `gs:0x30` on Windows, and fs base is the TIB on
    # Linux); with the M thunk already folding the TIB into rX, the add
    # would double it.  Replace the pair with one I-thunk call computing
    # D = TIB+tpoff unconditionally -- host-independent semantics.
    mats_by_reg = {}
    for ma, mi in mats.items():
        mats_by_reg.setdefault(mi["reg"], []).append(ma)
    for reg in mats_by_reg:
        mats_by_reg[reg].sort()
    FS0_RE = re.compile(r"^mov\s+%fs:0x0,(%\w+)$")
    ADD_RE = re.compile(r"^add\s+%(r\w+),(%\w+)$")
    for addr, bs, text in insns:
        m = FS0_RE.match(re.sub(r"\s+", " ", text).strip())
        if not m or len(bs) != 9:
            continue  # only the canonical 9-byte mov %fs:0x0,%reg form
        dest = m.group(1)
        i = idx_of[addr]
        if i + 1 >= len(insns):
            continue
        n_addr, n_bs, n_text = insns[i + 1]
        if n_addr != addr + len(bs):
            continue
        a = ADD_RE.match(n_text.strip())
        if not a or a.group(2) != dest:
            continue
        mat_reg = a.group(1).lstrip("%")
        dest = dest.lstrip("%")
        if mat_reg == dest:
            continue
        cand = mats_by_reg.get(mat_reg, [])
        j = bisect.bisect_right(cand, n_addr)
        if not j:
            continue
        mat_addr = cand[j - 1]
        if mat_addr not in targets_m:
            continue
        targets_i.append({
            "vaddr": addr,
            "file_off": _vaddr_to_off(data, addr),
            "size": 9,
            "add_vaddr": n_addr,
            "add_off": _vaddr_to_off(data, n_addr),
            "add_size": len(n_bs),
            "dest": dest,
            "imm": mats[mat_addr]["imm"],
            "text": text,
        })

    return {
        "sites": fs_sites,
        "U": targets_u,
        "M": targets_m,
        "I": targets_i,
        "gaps": gaps,
    }


def _tib_load(scratch):
    """`mov %gs:0x30, %scratch` — the morphable TIB idiom (same bytes
    libcosmo's own morph scanner recognizes: 65 48/4c 8b modrm 25 30 00 00 00)."""
    rex = 0x48 | (0x04 if scratch >= 8 else 0)
    modrm = 0x04 | ((scratch & 7) << 3)
    return bytes((0x65, rex, 0x8B, modrm, 0x25, 0x30, 0x00, 0x00, 0x00))


def _pick_scratch(avoid):
    for r in _SCRATCH_PREF:
        if r not in avoid:
            return r
    return 11


def _bytes_str(b):
    return ", ".join("0x%02x" % x for x in b)


def _reencode(site, scratch):
    """Absolute site with [disp32] replaced by disp32(%scratch)."""
    rex = 0x40
    if site["rex"] & 0x08:
        rex |= 0x08
    if site["rex"] & 0x04:
        rex |= 0x04
    if scratch >= 8:
        rex |= 0x01
    parts = bytearray(site.get("prefixes", b""))
    if rex != 0x40:
        parts.append(rex)
    parts += site["ops"]
    parts.append(0x80 | (((site["modrm"] >> 3) & 7) << 3) | (scratch & 7))
    parts += struct.pack("<i", site["disp"])
    parts += site["imm"]
    return bytes(parts)


def _reencode_base(site, scratch):
    """Register-relative site with [base+disp] replaced by
    disp32(%base, %scratch, 1) — scratch holds the TIB."""
    rex = 0x40
    if site["rex"] & 0x08:
        rex |= 0x08
    if site["rex"] & 0x04:
        rex |= 0x04
    if scratch >= 8:
        rex |= 0x02  # X: extends the SIB index (the TIB scratch)
    if site["rex"] & 0x01:
        rex |= 0x01  # B: extends the SIB base (the original base register)
    parts = bytearray(site.get("prefixes", b""))
    if rex != 0x40:
        parts.append(rex)
    parts += site["ops"]
    # Force mod=10 rm=100 (SIB+disp32).  The reg field must be masked to 3
    # bits: a plain `>>3 <<3` round-trip carries the original mod bits along,
    # so disp8 (mod=01) sites would come out as mod=11 (register-direct) and
    # the thunk body would decode as garbage.
    parts.append(0x80 | (((site["modrm"] >> 3) & 7) << 3) | 4)
    parts.append(((scratch & 7) << 3) | (site["base_reg"] & 7))
    parts += struct.pack("<i", site["disp"])
    parts += site["imm"]
    return bytes(parts)


def _push_bytes(reg):
    return bytes((0x41, 0x50 + (reg - 8))) if reg >= 8 else bytes((0x50 + reg,))


def _pop_bytes(reg):
    return bytes((0x41, 0x58 + (reg - 8))) if reg >= 8 else bytes((0x58 + reg,))


def build_thunk_asm(targets_u, targets_m, targets_i=()):
    """Emit one thunk per target; returns (asm_source, [name per target]).

    U thunks: load TIB into a scratch, redo the access, restore, ret.
    M thunks (gas, relocation against __hostos): on Windows yield
    reg = TIB+tpoff, elsewhere yield reg = tpoff (via push-imm32/pop so the
    thunk's own byte stream contains no `mov $imm,%reg` for a pass-2 rescan
    to mistake for a real materialization).
    I thunks: replace std's whole `mov %gs:0x30,%rD; add %rX,%rD` TLS-address
    idiom when rX's materialization is M-rewritten (the add would double-add
    the TIB base).  The thunk yields D = TIB+tpoff unconditionally -- the
    pair's native semantic is host-independent (TP-relative), so unlike M
    thunks no __hostos branch is needed.
    """
    out = [".text", "\t.p2align 4"]
    names = []
    idx = 0
    for site in targets_u:
        name = "__apetls_%d" % idx
        idx += 1
        names.append(name)
        avoid = {site["operand_reg"]}
        if site["kind"] == "base":
            avoid.add(site["base_reg"])
        scratch = _pick_scratch(avoid)
        out.append("\t.globl %s" % name)
        out.append("\t.type %s, @function" % name)
        out.append("%s:" % name)
        # The rewritten site looks like a plain instruction to the compiler,
        # which is free to keep live values in any register across it; the
        # thunk has to leave everything but the operand alone.
        out.append("\t.byte " + _bytes_str(_push_bytes(scratch)))
        out.append("\t.byte " + _bytes_str(_tib_load(scratch)))
        if site["kind"] == "abs":
            body = _reencode(site, scratch)
        else:
            body = _reencode_base(site, scratch)
        out.append("\t.byte " + _bytes_str(body))
        out.append("\t.byte " + _bytes_str(_pop_bytes(scratch)))
        out.append("\tret")
        out.append("\t.size %s, .-%s" % (name, name))
    for mat_addr in sorted(targets_m):
        mat = targets_m[mat_addr]
        name = "__apetls_%d" % idx
        idx += 1
        names.append(name)
        dest = mat["reg"]
        dest_num = _REG_NUM[dest]
        out.append("\t.globl %s" % name)
        out.append("\t.type %s, @function" % name)
        out.append("%s:" % name)
        out.append("\tpushf")
        if dest != "r10":
            out.append("\tpush %r10")
        out.append("\ttestb $%d, __hostos(%%rip)" % _HOSTOS_WIN_BITS)
        out.append("\tjnz 2f")
        # Non-Windows: reg = tpoff.  push-imm32 sign-extends; pop writes the
        # destination.  No `mov $imm,%reg` byte pattern for the pass-2
        # analyzer's materialization scan to pick up as a phantom target.
        out.append("\t.byte 0x68, " + _bytes_str(struct.pack("<i", mat["imm"])))
        out.append("\t.byte " + _bytes_str(_pop_bytes(dest_num)))
        out.append("\tjmp 3f")
        out.append("2:\tmovq %gs:0x30, %r10")
        out.append("\tleaq %d(%%r10), %%%s" % (mat["imm"], dest))
        out.append("3:")
        if dest != "r10":
            out.append("\tpop %r10")
        out.append("\tpopf")
        out.append("\tret")
    for site in targets_i:
        name = "__apetls_%d" % idx
        idx += 1
        names.append(name)
        dest = site["dest"]
        dest_num = _REG_NUM[dest]
        out.append("\t.globl %s" % name)
        out.append("\t.type %s, @function" % name)
        out.append("%s:" % name)
        out.append("\tpushf")
        if dest != "r10":
            out.append("\tpush %r10")
        out.append("\tmovq %gs:0x30, %r10")
        out.append("\tleaq %d(%%r10), %%%s" % (site["imm"], dest))
        if dest != "r10":
            out.append("\tpop %r10")
        out.append("\tpopf")
        out.append("\tret")
        out.append("\t.size %s, .-%s" % (name, name))
    return "\n".join(out) + "\n", names


def map_thunk_addrs(map_path):
    """{symbol: vaddr} for __apetls_* symbols from a GNU ld map file."""
    out = {}
    if not os.path.exists(map_path):
        return out
    rx = re.compile(r"^\s*(0x[0-9a-fA-F]+)\s+(__apetls_\d+)\s*$")
    with open(map_path, "r", errors="replace") as f:
        for line in f:
            m = rx.match(line)
            if m:
                out.setdefault(m.group(2), int(m.group(1), 16))
    return out


def patch_sites(data, targets, vaddrs):
    """Replace each target with `nop*; call thunk` (same length as the original).

    I targets (TLS-address idioms) patch TWO sites: the 9-byte
    `mov %gs:0x30,%rD` becomes `nop*; call thunk` and the trailing
    `add %rX,%rD` becomes plain nops (the thunk already computed D).
    """
    out = bytearray(data)
    for target, va in zip(targets, vaddrs):
        if "add_vaddr" in target:
            size = int(target["size"])
            nops = size - 5
            rel = int(va) - (target["vaddr"] + size)
            if not -0x80000000 <= rel <= 0x7FFFFFFF:
                raise ValueError("thunk at %#x out of rel32 range" % va)
            if target["file_off"] is None or target["add_off"] is None:
                raise ValueError("no file offset for idiom at %#x" % target["vaddr"])
            out[target["file_off"] : target["file_off"] + size] = (
                b"\x90" * nops + b"\xe8" + struct.pack("<i", rel)
            )
            out[target["add_off"] : target["add_off"] + target["add_size"]] = (
                b"\x90" * int(target["add_size"])
            )
            continue
        size = int(target["size"])
        nops = size - 5
        if nops < 0:
            raise ValueError("instruction at %#x shorter than a call" % target["vaddr"])
        rel = int(va) - (target["vaddr"] + size)
        if not -0x80000000 <= rel <= 0x7FFFFFFF:
            raise ValueError("thunk at %#x out of rel32 range" % va)
        seq = b"\x90" * nops + b"\xe8" + struct.pack("<i", rel)
        if target["file_off"] is None:
            raise ValueError("no file offset for %#x" % target["vaddr"])
        out[target["file_off"] : target["file_off"] + size] = seq
    return bytes(out)


def fix_binary(elf_path, relink, gcc, work_dir, log=print):
    """Two-pass fix: scan, generate+link thunks, then patch the call sites.

    `relink(extra_args)` must re-run the original link command with the
    given extra arguments appended; it returns the process exit code.
    """
    if os.environ.get("APE_NO_FS_TLS_FIX") == "1":
        return 0
    if os.environ.get("APE_TLS_FIX") == "0":
        log("apetls: TLS rewrite skipped (APE_TLS_FIX=0)")
        return 0
    log("apetls: rev-idiom-thunks (gs30+add pair -> I-thunk when mat is M)")
    objdump = _find_objdump(gcc)
    try:
        plan = analyze(elf_path, objdump, log)
    except (OSError, RuntimeError) as exc:
        log("apetls: TLS scan failed: %s" % exc)
        return 1
    dbg = os.environ.get("APE_TLSFIX_DEBUG")
    if dbg:
        with open(elf_path, "rb") as f:
            with open(dbg, "wb") as g:
                g.write(f.read())
    targets_u = plan["U"]
    targets_m = plan["M"]
    targets_i = plan["I"]
    for s in plan["gaps"]:
        log(
            "apetls: WARNING: unfixable TLS site at %#x (%s)"
            % (s["vaddr"], s["text"][:60])
        )
    if not targets_u and not targets_m and not targets_i:
        if plan["sites"]:
            log("apetls: %d fs TLS site(s), none rewritable" % len(plan["sites"]))
        return 0
    os.makedirs(work_dir, exist_ok=True)
    s_path = os.path.join(work_dir, "apetls-thunks.s")
    o_path = os.path.join(work_dir, "apetls-thunks.o")
    asm, names = build_thunk_asm(targets_u, targets_m, targets_i)
    with open(s_path, "w", encoding="ascii") as f:
        f.write(asm)
    r = subprocess.call([gcc, "-c", s_path, "-o", o_path])
    if r != 0:
        log("apetls: assembling %d TLS thunks failed" % len(names))
        return r
    # --gc-sections would drop the thunks: nothing references them until
    # after the patch below, so force them to stay alive during the link.
    # The map file recovers thunk addresses even when --strip-all removed
    # the symbol table (starship's release profile).
    # The thunk object is appended LAST: its .text must not precede any real
    # site, or the pass-2 rescan would see its (now push-imm32, formerly
    # mov-imm) fallback bytes as the nearest materialization for early sites.
    map_path = os.path.join(work_dir, "apetls.map")
    extra = []
    for name in names:
        extra.append("-Wl,--undefined=%s" % name)
    extra.append("-Wl,-Map,%s" % map_path)
    extra.append(o_path)
    r = relink(extra)
    if r != 0:
        log("apetls: relink with TLS thunks failed")
        return r
    try:
        plan = analyze(elf_path, objdump, log)
    except (OSError, RuntimeError) as exc:
        log("apetls: TLS rescan failed: %s" % exc)
        return 1
    if (
        len(plan["U"]) != len(targets_u)
        or len(plan["M"]) != len(targets_m)
        or len(plan["I"]) != len(targets_i)
    ):
        log(
            "apetls: TLS target count changed across the relink "
            "(U %d -> %d, M %d -> %d, I %d -> %d)"
            % (
                len(targets_u),
                len(plan["U"]),
                len(targets_m),
                len(plan["M"]),
                len(targets_i),
                len(plan["I"]),
            )
        )
        return 1
    with open(elf_path, "rb") as f:
        data = f.read()
    addrs = map_thunk_addrs(map_path)
    vaddrs = []
    for i, name in enumerate(names):
        va = addrs.get(name)
        if va is None:
            va = elf_symbol_vaddr(data, name)
        if va is None:
            log("apetls: thunk symbol %s missing after link" % name)
            return 1
        vaddrs.append(va)
    patched_targets = list(plan["U"])
    for mat_addr in sorted(plan["M"]):
        patched_targets.append(plan["M"][mat_addr])
    patched_targets.extend(plan["I"])
    with open(elf_path, "wb") as f:
        f.write(patch_sites(data, patched_targets, vaddrs))
    covered = len(plan["sites"]) - len(plan["gaps"]) + len(plan["I"])
    via_mat = sum(1 for s in plan["sites"] if "mat" in s)
    log(
        "apetls: rewrote %d TLS site(s): %d in place, %d via %d materialization(s), "
        "%d idiom pair(s)"
        % (covered, len(plan["U"]), via_mat, len(plan["M"]), len(plan["I"]))
    )
    return 0


def main(argv):
    if len(argv) < 2:
        sys.stderr.write(__doc__ or "")
        return 2
    for path in argv[1:]:
        try:
            plan = analyze(path)
        except (OSError, RuntimeError) as exc:
            print("%s: scan failed: %s" % (path, exc))
            continue
        print(
            "%s: %d fs site(s): %d use-site thunk(s), %d materialization "
            "thunk(s), %d gap(s)"
            % (path, len(plan["sites"]), len(plan["U"]), len(plan["M"]),
               len(plan["gaps"]))
        )
        for s in plan["sites"]:
            note = "M:%#x" % s["mat"] if "mat" in s else ""
            print("  %#x  size=%d %-4s disp=%#x  %s  %s" % (
                s["vaddr"], s["size"], s["kind"], s["disp"] & 0xffffffff,
                note, s["text"][:70]))
        for s in plan["gaps"]:
            print("  GAP %#x size=%d %s" % (s["vaddr"], s["size"], s["text"][:60]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
