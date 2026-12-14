from dt_shell import DTCommandAbs, DTShell

from .._workflow import run_workflow


class DTCommand(DTCommandAbs):
    help = "Validate an installed ML algorithm on the selected device"

    @staticmethod
    def command(shell: DTShell, args: list[str]) -> None:
        run_workflow("test", DTCommand.help, args)
