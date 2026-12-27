"""Locate the browser runtime without invoking a video framework or npm downloads."""
import ctypes
import json
import os
import shutil
import sys
from pathlib import Path

_CLONEFILE_FN = None
_CLONEFILE_CHECKED = False


def _get_clonefile():
    global _CLONEFILE_FN, _CLONEFILE_CHECKED
    if _CLONEFILE_CHECKED:
        return _CLONEFILE_FN
    _CLONEFILE_CHECKED = True
    if sys.platform == 'darwin':
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            fn = getattr(libc, 'clonefile', None)
            if fn is not None:
                fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
                fn.restype = ctypes.c_int
                _CLONEFILE_FN = fn
        except OSError:
            _CLONEFILE_FN = None
    return _CLONEFILE_FN


def copy_file_cow(src, dst, *, follow_symlinks=True):
    """Copy a file using OS Copy-on-Write (APFS clonefile on macOS) when available, else shutil.copy2.

    Unlike hardlinks, Copy-on-Write creates an independent file with its own inode: in-place writes
    or truncation on the destination NEVER mutate the source.
    """
    src_path = Path(src)
    dst_path = Path(dst)
    if follow_symlinks or not src_path.is_symlink():
        fn = _get_clonefile()
        if fn is not None and src_path.is_file():
            try:
                if dst_path.exists() or dst_path.is_symlink():
                    dst_path.unlink()
                rc = fn(os.fsencode(src_path), os.fsencode(dst_path), 0)
                if rc == 0:
                    return str(dst_path)
            except OSError:
                pass
    return shutil.copy2(src, dst, follow_symlinks=follow_symlinks)


def subprocess_env():
    env = os.environ.copy()
    if os.name != 'nt':
        env['PATH'] = os.pathsep.join([env.get('PATH', ''), '/opt/homebrew/bin', '/usr/local/bin'])
    return env


def parse_size(size):
    width, height = map(int, str(size or '1280x720').lower().replace(' ', '').replace('×', 'x').replace('*', 'x').split('x'))
    if not (2 <= width <= 8192 and 2 <= height <= 8192) or width % 2 or height % 2:
        raise ValueError('Video dimensions must be even integers between 2 and 8192.')
    return width, height


def modules_dir():
    configured = os.environ.get('AIGC_MOTION_MODULES')
    root = Path(configured) if configured else Path(__file__).parent / 'node_modules'
    for name in ('puppeteer-core', 'three', 'gsap'):
        if not (root / name / 'package.json').is_file():
            raise RuntimeError('Motion runtime missing. Run npm ci in core/infra/motion, or reinstall Studio.')
    return root.resolve()


def browser_path():
    configured = os.environ.get('AIGC_BROWSER_PATH')
    candidates = [configured, shutil.which('chrome'), shutil.which('chromium'),
                  '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
                  '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
                  str(Path(os.environ.get('PROGRAMFILES', 'C:/Program Files')) / 'Google/Chrome/Application/chrome.exe'),
                  str(Path(os.environ.get('LOCALAPPDATA', '')) / 'Google/Chrome/Application/chrome.exe')]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    raise RuntimeError('Chrome is unavailable. Set AIGC_BROWSER_PATH to a Chrome/Chromium executable.')


def _copy_if_needed(src, dst):
    """Copy a vendored asset only when missing or changed, avoiding concurrent Windows file locks."""
    src_path, dst_path = Path(src), Path(dst)
    try:
        if dst_path.is_file() and dst_path.stat().st_size == src_path.stat().st_size:
            return str(dst_path)
    except OSError:
        pass
    try:
        return copy_file_cow(src, dst)
    except PermissionError:
        if dst_path.is_file():
            return str(dst_path)
        raise


def _vendor_source_stamp(modules: Path) -> dict:
    def _stat_key(p: Path) -> str:
        st = p.stat()
        return f'{st.st_size}:{st.st_mtime_ns}'

    return {
        'modules': str(modules),
        'three_pkg': _stat_key(modules / 'three/package.json'),
        'gsap_pkg': _stat_key(modules / 'gsap/package.json'),
        'gsap_min': _stat_key(modules / 'gsap/dist/gsap.min.js'),
        'three_mod': _stat_key(modules / 'three/build/three.module.js'),
    }


def _vendor_is_current(work: Path, expected_stamp: dict) -> bool:
    vendor = work / 'vendor'
    stamp_file = vendor / '.vendor_stamp.json'
    if not (
        stamp_file.is_file()
        and (vendor / 'gsap.min.js').is_file()
        and (vendor / 'three/build/three.module.js').is_file()
        and (vendor / 'three/examples/jsm').is_dir()
    ):
        return False
    try:
        return json.loads(stamp_file.read_text(encoding='utf-8')) == expected_stamp
    except (OSError, ValueError):
        return False


def prepare_assets(work):
    """Install shared local JS without touching an editing plan's payload."""
    work = Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    modules = modules_dir()
    expected = _vendor_source_stamp(modules)
    if _vendor_is_current(work, expected):
        return
    vendor = work / 'vendor'
    shutil.copytree(modules / 'three/build', vendor / 'three/build', dirs_exist_ok=True, copy_function=_copy_if_needed)
    shutil.copytree(modules / 'three/examples/jsm', vendor / 'three/examples/jsm', dirs_exist_ok=True, copy_function=_copy_if_needed)
    vendor.mkdir(exist_ok=True)
    _copy_if_needed(modules / 'gsap/dist/gsap.min.js', vendor / 'gsap.min.js')
    tmp = vendor / f'.vendor_stamp.{os.getpid()}.tmp'
    try:
        tmp.write_text(json.dumps(expected, sort_keys=True), encoding='utf-8')
        os.replace(tmp, vendor / '.vendor_stamp.json')
    except OSError:
        tmp.unlink(missing_ok=True)


def prepare(work, payload):
    """Install local assets and a project-scoped renderer command."""
    work = Path(work).resolve()
    prepare_assets(work)
    (work / 'studio-payload.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    engine = Path(__file__).resolve().parents[3]
    (work / 'render.py').write_text(
        'import sys\nfrom pathlib import Path\n'
        f'sys.path.insert(0, {str(engine)!r})\n'
        'from core.infra.motion.renderer import main\n'
        'if __name__ == "__main__": main(Path(__file__).resolve().parent)\n', encoding='utf-8')
