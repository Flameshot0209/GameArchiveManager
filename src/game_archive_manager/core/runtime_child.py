"""Preserve the selected import root across isolated generated child launches."""
from pathlib import Path
import sys

# Only established application child-work entrypoints. No arbitrary command.
_MODULES = frozenset({
    "game_archive_manager.core.runtime_benchmark",
    "game_archive_manager.core.runtime_package",
    "game_archive_manager.core.setup_assessment",
    "game_archive_manager.library.native_download_recovery",
    "game_archive_manager.library.native_restart_recovery",
    "game_archive_manager.library.generated_library_workspace",
    "game_archive_manager.library.generated_mixed_benchmark",
    "game_archive_manager.library.generated_acquisition_workspace",
})
_BOOTSTRAP = ("import sys,runpy; sys.path.insert(0,sys.argv.pop(1)); "
              "module=sys.argv.pop(1); sys.argv[0]=module; runpy.run_module(module,run_name='__main__')")


def _validate(module, args):
    if type(module) is not str or module not in _MODULES or any(type(x) is not str for x in args):
        raise ValueError("Exact predefined generated application child command required.")


def isolated_module_command(site, module, args, *, executable=None):
    args = list(args)
    _validate(module, args)
    site = Path(site)
    from .runtime_root import _directory
    _directory(site)
    return str(sys.executable if executable is None else executable), ["-I", "-S", "-B", "-c", _BOOTSTRAP, str(site), module, *args]


def runtime_module_command(module, args):
    args = list(args)
    _validate(module, args)
    if sys.flags.isolated and sys.flags.no_site:
        # The package bootstrap explicitly inserted exactly this root. Refuse
        # surprising isolated contexts instead of falling back to host site.
        site = Path(__file__).resolve(strict=True).parents[2]
        if not sys.path or Path(sys.path[0]) != site:
            raise ValueError("Isolated application import root does not match its loaded module.")
        return isolated_module_command(site, module, args)
    return sys.executable, ["-B", "-m", module, *args]
