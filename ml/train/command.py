from dt_shell import DTCommandAbs, DTShell

from .._workflow import run_workflow


class DTCommand(DTCommandAbs):
    help = "Train an installed ML algorithm against locally reachable Duckiematrix Gym Engines"

    @staticmethod
    def command(shell: DTShell, args: list[str]) -> None:
        run_workflow("train", DTCommand.help, args)
