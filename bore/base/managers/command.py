import typing
import inspect

from typing import List, Optional
from dataclasses import dataclass
from discord.ext.commands import Command, CooldownMapping


@dataclass
class Parameter:
    name: str
    optional: bool


@property
def example(self: Command) -> str:
    return self.__original_kwargs__.get("example") or self.__original_kwargs__.get(
        "extra", ""
    )


@property
def parameters(self: Command) -> str:
    return ", ".join(
        name
        for name, param in list(inspect.signature(self.callback).parameters.items())[2:]
    )


@property
def parameter_details(self: Command) -> List[Parameter]:
    return [
        Parameter(
            name=name,
            optional=param.default is not inspect.Parameter.empty,
        )
        for name, param in list(inspect.signature(self.callback).parameters.items())[2:]
    ]


@property
def syntax(self: Command) -> str:
    parts = [self.qualified_name]

    for param in self.parameter_details:
        parts.append(f"[{param.name}]")

    return " ".join(parts)


@property
def flags(self: Command) -> List[str]:
    return list(self.__original_kwargs__.get("flags", []))


@property
def cooldown(self: Command) -> Optional[typing.Any]:
    return getattr(self.callback, "__commands_cooldown__", None)


@property
def cooldown_text(self: Command) -> Optional[str]:
    cooldown = self.cooldown

    if not cooldown:
        return None

    # The decorator stores a CooldownMapping on the callback; read the
    # wrapped Cooldown off it when that is the case.
    if isinstance(cooldown, CooldownMapping):
        cooldown = cooldown._cooldown
        bucket_type = self.cooldown._type
    else:
        bucket_type = cooldown.type

    return f"{cooldown.rate} per {cooldown.per}s ({bucket_type.name})"


@property
def permissions(self: Command) -> List[str]:
    seen: List[str] = []

    for check in self.checks:
        for perm, val in (
            list(getattr(check, "__commands_permissions__", {}).items())
            + [
                (perm, val)
                for cell in check.__closure__ or []
                for perm, val in (
                    cell.cell_contents.items()
                    if isinstance(cell.cell_contents, dict)
                    else []
                )
            ]
        ):
            if not val:
                continue

            name = perm.replace("_", " ").title()
            if name not in seen:
                seen.append(name)

    return seen


Command.example = example
Command.parameters = parameters
Command.parameter_details = parameter_details
Command.syntax = syntax
Command.flags = flags
Command.cooldown = cooldown
Command.cooldown_text = cooldown_text
Command.permissions = permissions
