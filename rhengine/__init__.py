"""Old name for `atlengine`, kept so existing imports keep working.

`import rhengine.alpha.book` returns the very same module object as
`import atlengine.alpha.book`, so state is shared and isinstance checks hold.
RobinhoodAgent and older notebooks still import `rhengine`; move them to
`atlengine`, then delete this folder.

ponytail: imports only. `python -m rhengine.x` is not aliased; use
`python -m atlengine.x`.
"""
import importlib
import importlib.abc
import importlib.util
import os
import sys

try:
    import atlengine
except ImportError:  # installed in a way that maps only this folder
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import atlengine

_OLD, _NEW = __name__ + ".", "atlengine."


class _Alias(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path=None, target=None):
        if name.startswith(_OLD):
            return importlib.util.spec_from_loader(name, self)
        return None

    def create_module(self, spec):
        return importlib.import_module(_NEW + spec.name[len(_OLD):])

    def exec_module(self, module):
        sys.modules[module.__spec__.name] = module  # keep the atlengine module, not a copy


if not any(isinstance(f, _Alias) for f in sys.meta_path):
    sys.meta_path.insert(0, _Alias())

sys.modules[__name__] = atlengine
