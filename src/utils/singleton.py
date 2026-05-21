from typing import Any, ClassVar

__all__ = ("Singleton",)


class _Singleton(type):
    """A metaclass that creates a Singleton base class when called."""

    _instances: ClassVar[dict["_Singleton", Any]] = {}

    def __call__(cls, *args: Any, **kwargs: Any):
        if cls not in cls._instances:
            cls._instances[cls] = super().__call__(*args, **kwargs)
        return cls._instances[cls]


class Singleton(_Singleton("SingletonMeta", (object,), {})):
    pass
