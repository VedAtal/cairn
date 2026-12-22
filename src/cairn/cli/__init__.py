import sys


def main() -> int:
    if sys.argv[1:2] == ["inject"]:  # every harness hook runs this, so it skips the rest of the CLI
        from .hooks import entry

        return entry(sys.argv[2:])
    from .main import main as cli

    return cli()
