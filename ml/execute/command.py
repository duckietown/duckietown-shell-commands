from dt_shell import DTCommandAbs, DTShell

from .._workflow import run_workflow


class DTCommand(DTCommandAbs):
    help = "Run a saved ML policy against locally reachable Duckiematrix Gym Engines"

    @staticmethod
    def command(shell: DTShell, args: list[str]) -> None:
        run_workflow("execute", DTCommand.help, args)
