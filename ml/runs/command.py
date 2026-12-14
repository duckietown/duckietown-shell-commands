import argparse
from pathlib import Path

from dt_shell import DTCommandAbs, DTShell, dtslogger

from .._workflow import add_verbose


class DTCommand(DTCommandAbs):
    help = "List saved ML checkpoint names"

    @staticmethod
    def command(shell: DTShell, args: list[str]) -> None:
        parser = argparse.ArgumentParser(prog="dts ml runs", description=DTCommand.help, allow_abbrev=False)
        add_verbose(parser)
        parsed = parser.parse_args(args)
        directory = Path.home() / ".duckietown" / "ml" / "runs"
        if parsed.verbose:
            dtslogger.info(f"ML checkpoint directory: {directory}")
        try:
            runs = sorted(path.stem for path in directory.iterdir() if path.suffix == ".pt" and path.is_file())
        except FileNotFoundError:
            runs = []
        except OSError as error:
            dtslogger.error(f"Could not list ML checkpoint names in {directory}: {error}")
            raise SystemExit(1) from error
        if not runs:
            dtslogger.info("No saved ML runs.")
        for name in runs:
            print(name)
