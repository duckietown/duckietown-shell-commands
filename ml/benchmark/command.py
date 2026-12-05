from dt_shell import DTCommandAbs, DTShell

from .._workflow import run_workflow


class DTCommand(DTCommandAbs):
    help = "Run a benchmark for an installed ML algorithm on the selected device"

    @staticmethod
    def command(shell: DTShell, args: list[str]) -> None:
        run_workflow("benchmark", DTCommand.help, args)
