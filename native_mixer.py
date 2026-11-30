"""Prepare private ACP output mixer paths without changing input mixer behavior.

This module only prepares files. Loading the profile and changing audio devices
are deliberately left to the caller.
"""
import os
import hashlib
import ctypes
from pathlib import Path
import re


def reserved_playback_steps(card_index: str) -> dict[tuple[str, int], int]:
    """Read ALSA's mixer without changing it; reserve one step below full scale.

    Some hardware volume wheels stop sending increase events when the physical
    mixer is at its maximum, even if the separate software volume is below it.
    Choose a raw hardware step, not a percentage: the latter may round back to
    maximum. Match ACP's playback rounding for its usual ``volume = zero``.
    Missing/invalid dB data, common capture/playback controls, muted and coarse
    steps are left alone. Failure to open/load the mixer is distinguishable from
    a successfully examined card that has no eligible controls.
    """
    if not isinstance(card_index, str) or not re.fullmatch(r'[0-9]+', card_index):
        raise OSError('Invalid ALSA card index')
    lib = ctypes.CDLL('libasound.so.2')
    ptr, number = ctypes.c_void_p, ctypes.c_long
    integer = ctypes.c_int
    number_ptr = ctypes.POINTER(number)
    signatures = {
        'snd_mixer_open': (integer, [ctypes.POINTER(ptr), integer]),
        'snd_mixer_attach': (integer, [ptr, ctypes.c_char_p]),
        'snd_mixer_selem_register': (integer, [ptr, ptr, ptr]),
        'snd_mixer_load': (integer, [ptr]),
        'snd_mixer_close': (integer, [ptr]),
        'snd_mixer_first_elem': (ptr, [ptr]),
        'snd_mixer_elem_next': (ptr, [ptr]),
        'snd_mixer_selem_is_active': (integer, [ptr]),
        'snd_mixer_selem_get_name': (ctypes.c_char_p, [ptr]),
        'snd_mixer_selem_get_index': (ctypes.c_uint, [ptr]),
        'snd_mixer_selem_has_playback_volume': (integer, [ptr]),
        'snd_mixer_selem_has_common_volume': (integer, [ptr]),
        'snd_mixer_selem_get_playback_volume_range': (integer, [ptr, number_ptr, number_ptr]),
        'snd_mixer_selem_ask_playback_dB_vol': (integer, [ptr, number, integer, number_ptr]),
        'snd_mixer_selem_ask_playback_vol_dB': (integer, [ptr, number, number_ptr]),
    }
    for name, (result, args) in signatures.items():
        function = getattr(lib, name)
        function.restype, function.argtypes = result, args

    def check(code: int, operation: str):
        if code < 0:
            raise OSError(-code, f'ALSA card {card_index}: {operation}')

    mixer = ptr()
    check(lib.snd_mixer_open(ctypes.byref(mixer), 0), 'open mixer')
    steps = {}
    try:
        check(lib.snd_mixer_attach(mixer, f'hw:{card_index}'.encode()), 'attach mixer')
        check(lib.snd_mixer_selem_register(mixer, None, None), 'register simple mixer')
        check(lib.snd_mixer_load(mixer), 'load mixer')
        element = lib.snd_mixer_first_elem(mixer)
        while element:
            current = element
            element = lib.snd_mixer_elem_next(element)
            if (lib.snd_mixer_selem_is_active(current) <= 0 or
                    lib.snd_mixer_selem_has_playback_volume(current) <= 0 or
                    lib.snd_mixer_selem_has_common_volume(current) != 0):
                continue
            low, high, unity = number(), number(), number()
            if lib.snd_mixer_selem_get_playback_volume_range(current, ctypes.byref(low), ctypes.byref(high)) < 0:
                continue
            # ACP represents an explicit constant as an unsigned 32-bit value.
            if not 0 <= low.value < high.value <= 0xffffffff:
                continue
            if (lib.snd_mixer_selem_ask_playback_dB_vol(current, 0, 1, ctypes.byref(unity)) < 0 or
                    unity.value != high.value):
                continue
            adjacent = high.value - 1
            unity_db, adjacent_db = number(), number()
            if (lib.snd_mixer_selem_ask_playback_vol_dB(current, unity.value, ctypes.byref(unity_db)) < 0 or
                    lib.snd_mixer_selem_ask_playback_vol_dB(current, adjacent, ctypes.byref(adjacent_db)) < 0):
                continue
            # ALSA's gain-mute sentinel is -9999999 centi-dB. Never pick a
            # muted, nonmonotonic, or unusually coarse neighbouring step.
            if adjacent_db.value <= -9999999 or not 0 <= unity_db.value - adjacent_db.value <= 300:
                continue
            raw_name = lib.snd_mixer_selem_get_name(current)
            if raw_name:
                try:
                    name = raw_name.decode('utf-8')
                except UnicodeDecodeError:
                    continue
                steps[(name, lib.snd_mixer_selem_get_index(current))] = adjacent
    finally:
        lib.snd_mixer_close(mixer)
    return steps


def find_profile(name: str = 'default.conf') -> Path:
    """Resolve an ACP profile using PipeWire's configuration search order."""
    requested = Path(name)
    if requested.is_absolute():
        if not requested.is_file():
            raise FileNotFoundError(requested)
        return requested.resolve()
    if '..' in requested.parts:
        raise ValueError('Profile path traversal is not allowed')
    config = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    roots = []
    if os.environ.get('ACP_PROFILES_DIR'):
        roots.append(Path(os.environ['ACP_PROFILES_DIR']))
    roots.extend(base / suffix / 'profile-sets'
                 for base in (config, Path('/etc'))
                 for suffix in ('alsa-card-profile/mixer', 'alsa-card-profile'))
    roots.append(Path('/usr/share/alsa-card-profile/mixer/profile-sets'))
    for root in roots:
        candidate = root / requested
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError(f'ACP profile not found: {name}')


def _body(line: str) -> str:
    return re.split(r'[;#]', line, maxsplit=1)[0].strip()


def _element_key(section: str) -> tuple[str, int] | None:
    """ACP accepts Element Name, 'Name', or "Name", with an optional index."""
    if not section.startswith('Element '):
        return None
    element = section[8:].strip()
    if element.startswith(('"', "'")):
        end = element.find(element[0], 1)
        if end < 0:
            return None
        name, suffix = element[1:end], element[end + 1:].strip()
    else:
        name, separator, index = element.partition(',')
        name, suffix = name.strip(), (separator + index).strip()
    if not name or (suffix and not re.fullmatch(r',\s*[0-9]+', suffix)):
        return None
    return name, int(suffix[1:]) if suffix else 0


def _element_lines(lines):
    key = None
    for line in lines:
        body = _body(line)
        if body.startswith('[') and body.endswith(']'):
            key = _element_key(body[1:-1].strip())
        yield line, body, key


def _prefix(folder: Path) -> str:
    return 'oab-' + hashlib.sha256(str(folder.resolve()).encode()).hexdigest()[:16] + '-'


def prepared_paths(profile: Path) -> dict[str, Path]:
    """Files the caller must expose in its user ACP ``paths`` directory.

    Publish these unique basenames (files or symlinks) before loading the profile.
    ACP requires lookup tokens to equal the loaded path basename; absolute path
    tokens cause duplicate-key assertions when multiple mappings share a path.
    """
    folder = Path(profile).parent.parent
    return {p.name: p for p in sorted((folder / 'paths').glob(_prefix(folder) + '*')) if p.is_file()}


def prepare_profile(source_profile: Path, output_dir: Path, paths_dir: Path,
                    fixed_pcm: int | None = None, *,
                    steps: dict[tuple[str, int], int] | None = None,
                    applied: set[tuple[str, int]] | None = None) -> Path:
    """Clone a profile and its output paths, keeping input paths untouched.

    Profile/mapping names are preserved; output ports get private basename tokens.
    The caller must publish ``prepared_paths(result)`` in a user ACP paths folder.
    The default
    ``zero`` volume asks ALSA for its nearest 0 dB step. ``fixed_pcm`` optionally
    supplies a device-specific raw step for the PCM playback element only.
    ``steps`` instead supplies automatically discovered raw steps indexed by
    ALSA element name and index. ``applied`` optionally receives those keys
    for which a reserved step was actually used.
    No source file is rewritten, and all inputs are validated before publishing.
    """
    source_profile = Path(source_profile).resolve(strict=True)
    paths_dir = Path(paths_dir).resolve(strict=True)
    output_dir = Path(output_dir).resolve()
    if fixed_pcm is not None and (type(fixed_pcm) is not int or fixed_pcm < 0):
        raise ValueError('fixed_pcm must be a nonnegative integer')
    steps = {} if steps is None else steps
    if any(not isinstance(key, tuple) or len(key) != 2 or not isinstance(key[0], str)
           or type(key[1]) is not int or key[1] < 0
           or type(value) is not int or not 0 <= value <= 0xffffffff
           for key, value in steps.items()):
        raise ValueError('Invalid reserved ALSA playback steps')
    if any(c.isspace() or c in '#;' for c in str(output_dir)):
        raise ValueError('ACP output directory must not contain whitespace or comment delimiters')
    pending: dict[Path, str] = {}
    sources: set[Path] = set()
    basenames: dict[str, Path] = {}
    active: set[Path] = set()
    root_paths: dict[Path, str] = {}
    prefix = _prefix(output_dir)

    def resolve_reference(value: str, parent: Path, root: Path) -> Path:
        reference = Path(value)
        if '..' in reference.parts:
            raise ValueError(f'ACP path traversal is not allowed: {value}')
        candidate = reference if reference.is_absolute() else parent / reference
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise ValueError(f'ACP reference escapes its source directory: {value}')
        if not resolved.is_file():
            raise ValueError(f'ACP reference is not a file: {value}')
        return resolved

    def enter(source: Path) -> list[str]:
        if source in active:
            raise ValueError(f'ACP include cycle: {source}')
        active.add(source)
        sources.add(source)
        return source.read_text().splitlines(keepends=True)

    def clone_output(source: Path) -> Path:
        previous = basenames.setdefault(source.name, source)
        if previous != source:
            raise ValueError(f'Ambiguous ACP output basename: {source.name}')
        target = output_dir / 'paths' / (prefix + source.name)
        if target in pending:
            return target
        result = []
        for line in enter(source):
            body = _body(line)
            if body.startswith('.include '):
                included = resolve_reference(body[9:].strip(), source.parent, paths_dir)
                result.append(f'.include {clone_output(included)}\n')
            else:
                result.append(line)
        active.remove(source)
        pending[target] = ''.join(result)
        return target

    def expand_profile(source: Path) -> str:
        result = []
        section = ''
        for line in enter(source):
            body = _body(line)
            if body.startswith('.include '):
                included = resolve_reference(body[9:].strip(), source.parent, source_profile.parent)
                expanded = expand_profile(included)
                result.append(expanded + ('' if expanded.endswith('\n') else '\n'))
                # ACP's recursive parser restores the caller's section on return.
                if section:
                    result.append(f'[{section}]\n')
            elif re.match(r'paths-output\s*=', body):
                values = body.split('=', 1)[1].split()
                rewritten = []
                for value in values:
                    original = resolve_reference(value + '.conf', paths_dir, paths_dir)
                    copied = clone_output(original)
                    root_paths[copied] = original.stem
                    rewritten.append(copied.name[:-5])
                result.append('paths-output = ' + ' '.join(rewritten) + '\n')
            else:
                if body.startswith('[') and body.endswith(']'):
                    section = body[1:-1].strip()
                result.append(line)
        active.remove(source)
        return ''.join(result)

    result = output_dir / 'profile-sets' / source_profile.name
    profile_content = expand_profile(source_profile)
    calibrated_keys = set()
    for line in profile_content.splitlines():
        body = _body(line)
        if body.startswith('[DecibelFix ') and body.endswith(']'):
            calibrated_keys.add(_element_key('Element ' + body[len('[DecibelFix '):-1].strip()))
    # Some routes share included elements, so account for limits and direction
    # overrides across all reachable output paths before applying raw steps.
    # A raw step is not safe if any route describes the corresponding control
    # as capture, or puts a lower limit on it. Retain the existing zero policy.
    capture_keys = set()
    limits = {}
    for content in pending.values():
        for _, body, key in _element_lines(content.splitlines()):
            if key is None:
                continue
            if re.fullmatch(r'direction\s*=\s*capture', body):
                capture_keys.add(key)
            if re.match(r'volume-limit\s*=', body):
                raw_limit = body.split('=', 1)[1].strip()
                limit = int(raw_limit) if re.fullmatch(r'[0-9]+', raw_limit) else -1
                limits[key] = min(limit, limits.get(key, limit))
    used = set()
    for target, content in pending.items():
        lines = []
        for line, body, key in _element_lines(content.splitlines(keepends=True)):
            if re.fullmatch(r'volume\s*=\s*merge', body):
                value = 'zero'
                if key not in capture_keys:
                    if fixed_pcm is not None and key == ('PCM', 0):
                        value = str(fixed_pcm)
                    elif key in steps and key not in calibrated_keys and steps[key] <= limits.get(key, 0xffffffff):
                        value = str(steps[key])
                        used.add(key)
                line = re.sub(r'(?<=\=)(\s*)merge\b', lambda m: m[1] + value, line, count=1)
            lines.append(line)
        pending[target] = ''.join(lines)
    pending[result] = profile_content
    for path, original_name in root_paths.items():
        # Keep translated stock labels even though ACP's internal port key changes.
        # An explicit description-key in the source still takes precedence.
        pending[path] = f'[General]\ndescription-key = {original_name}\n' + pending[path]
    for target in pending:
        resolved = target.resolve()
        if not resolved.is_relative_to(output_dir) or resolved in sources:
            raise ValueError(f'Unsafe ACP output destination: {target}')
    for target, content in pending.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    if applied is not None:
        applied.update(used)
    return result
