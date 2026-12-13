from dt_shell import DTCommandAbs, DTShell

from utils.duckiematrix_unity_utils import run_unity_development


class DTCommand(DTCommandAbs):
    help = "Build the Duckiematrix Renderer with Unity without uploading it."

    @staticmethod
    def command(shell: DTShell, args: list[str], **kwargs) -> None:
        run_unity_development("build", args)
