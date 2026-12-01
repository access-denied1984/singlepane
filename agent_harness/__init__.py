"""The old name of the package. `agent_harness.X.Y` is the module `singlepane.X.Y` (the same module object, whichever
name is imported first); nothing else lives here."""
import importlib
import importlib.abc
import importlib.util
import sys

OLD, NEW = __name__, "singlepane"


class _Alias(importlib.abc.Loader):
    """Hands the import system the module that is already (or is now) imported under the new name."""

    def __init__(self, module):
        self.module = module

    def create_module(self, spec):
        return self.module

    def exec_module(self, module):
        """The module ran under its own name."""

    def get_code(self, fullname):
        """`python -m agent_harness.X.Y` (runpy) runs the code of the module under its new name."""
        return self._real().get_code(self.module.__name__)

    def get_source(self, fullname):
        return self._real().get_source(self.module.__name__)

    def is_package(self, fullname):
        return hasattr(self.module, "__path__")

    def _real(self):
        return self.module.__spec__.loader


class AliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith(OLD + ".") or fullname == OLD + ".__main__":
            return None
        module = importlib.import_module(NEW + fullname[len(OLD):])
        spec = importlib.util.spec_from_loader(fullname, _Alias(module), is_package=hasattr(module, "__path__"))
        return spec


if not any(isinstance(finder, AliasFinder) for finder in sys.meta_path):
    sys.meta_path.insert(0, AliasFinder())
