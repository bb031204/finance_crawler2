"""Bounded groups of allowed search domains; never change access permissions."""


def rotating_domains(domains, turn, width=1, rotate=True):
    allowed = list(dict.fromkeys(domains))
    if not rotate or not allowed:
        return allowed
    width = min(width, len(allowed))
    return [allowed[(turn * width + index) % len(allowed)] for index in range(width)]
