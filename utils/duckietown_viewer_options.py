import argparse
from dataclasses import dataclass

SUPPORTED_OS_FAMILIES = ("linux", "macos", "windows")


@dataclass(frozen=True)
class ViewerOptions:
    browser: bool
    fullscreen: bool
    on_top: bool
    enable_hardware_acceleration: bool
    local: bool
    no_pull: bool
    verbose: bool
    os_family: str

    @classmethod
    def from_parsed(
        cls, parser: argparse.ArgumentParser, parsed: argparse.Namespace, *, requires_viewer: bool = False,
    ) -> "ViewerOptions":
        options = cls(
            browser=parsed.browser,
            fullscreen=parsed.fullscreen,
            on_top=parsed.on_top,
            enable_hardware_acceleration=parsed.enable_hardware_acceleration,
            local=parsed.local,
            no_pull=parsed.no_pull,
            verbose=parsed.verbose,
            os_family=parsed.os_family,
        )
        if requires_viewer and not parsed.viewer and any((
            options.browser, options.fullscreen, options.on_top, options.enable_hardware_acceleration,
            options.local, options.no_pull, options.os_family,
        )):
            parser.error("Viewer options other than --verbose require --viewer.")
        return options


def add_viewer_options(parser: argparse.ArgumentParser, *, requires_viewer: bool = False) -> None:
    group = parser.add_argument_group("Viewer options (require --viewer)" if requires_viewer else "Viewer options")
    target = group.add_mutually_exclusive_group()
    target.add_argument("--browser", action="store_true", help="Open the Viewer in a browser.")
    target.add_argument(
        "-os", "--os-family", default="", choices=SUPPORTED_OS_FAMILIES,
        help="Select the OS family for the native Viewer.",
    )
    group.add_argument("--fullscreen", action="store_true", help="Open the native Viewer in fullscreen mode.")
    group.add_argument("--on-top", action="store_true", help="Keep the native Viewer on top of other windows.")
    group.add_argument(
        "--enable-hardware-acceleration", action="store_true",
        help="Enable hardware acceleration in the native Viewer.",
    )
    group.add_argument(
        "--local", action="store_true", help="Open the Viewer locally instead of delegating it to the host.",
    )
    group.add_argument("--no-pull", action="store_true", help="Use a locally built Viewer image.")
    if not requires_viewer:
        group.add_argument("-vv", "--verbose", action="store_true", help="Show Viewer diagnostics.")
