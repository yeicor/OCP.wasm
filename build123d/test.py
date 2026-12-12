import asyncio
import logging
import os
import sys


def _patch_micropip_to_skip_eager_dynlib_loading() -> None:
    """Stop Pyodide from eagerly loading wheel shared libraries.

    Inside a ``pyodide venv`` (i.e. Pyodide hosted by Node) awaiting
    ``loadDynlib`` from Python deadlocks: the emscripten ``dlopen`` promise
    never resumes, so ``micropip.install`` hangs forever while installing
    numpy, nanocct or OCP. Importing the same wheel later works because
    Pyodide's import hook loads the library on demand.

    Pyodide's installer gets the list of libraries to load right after
    unpacking a wheel, so return an empty list: everything else (dependency
    resolution, checksums, bookkeeping) stays in Pyodide and micropip. This
    only applies to the test harness; browser bootstraps keep the regular,
    eager install path.
    """

    try:
        import js  # type: ignore
        from pyodide import _package_loader  # type: ignore
        from pyodide.ffi import to_js  # type: ignore

        if getattr(js, "process", None) is None:  # pragma: no cover - browser
            return
    except Exception:  # pragma: no cover - not running in Pyodide, or a
        # Pyodide update moved the private API patched below. Falling back to
        # the regular installer keeps runtimes where it works unaffected.
        logging.getLogger("build123d_test_bootstrap").warning(
            "Could not disable eager dynamic-library loading in Pyodide; "
            "installing wheels the regular way.",
            exc_info=True,
        )
        return

    original_unpack_buffer = _package_loader.unpack_buffer

    def unpack_buffer(buffer, **kwargs):
        kwargs["calculate_dynlibs"] = False
        original_unpack_buffer(buffer, **kwargs)
        # Pyodide iterates over the returned libraries; none means "load
        # nothing now" and the import hook takes over on first import.
        return to_js([])

    _package_loader.unpack_buffer = unpack_buffer


async def main():
    branch = os.environ.get("BUILD123D_BRANCH") or (
        sys.argv[1] if len(sys.argv) > 1 else "dev"
    )
    if not branch.startswith("github:"):
        branch = "github:" + branch  # Force using the sources that include tests

    os.environ["_install_build123d_from_github_also_optional"] = "true"

    if sys.platform == "emscripten":
        import pyodide.http

        _patch_micropip_to_skip_eager_dynlib_loading()

        _orig_pyfetch = pyodide.http.pyfetch

        async def _retrying_pyfetch(request, *args, **kwargs):
            max_attempts = 5
            for attempt in range(1, max_attempts + 1):
                try:
                    return await _orig_pyfetch(request, *args, **kwargs)
                except Exception as e:
                    if attempt == max_attempts:
                        raise
                    logging.getLogger("build123d_test_bootstrap").warning(
                        "pyfetch failed for %s (%s); retrying (%d/%d)...",
                        request,
                        e,
                        attempt,
                        max_attempts,
                    )
                    await asyncio.sleep(1.5 * attempt)

        pyodide.http.pyfetch = _retrying_pyfetch

    import bootstrap as _bootstrap_module

    extracted_dir = await _bootstrap_module.bootstrap(branch, debug=True)
    assert extracted_dir is not None, "Bootstrap failed to install build123d sources"

    if sys.platform == "emscripten":
        # Hackier patches that are required for passing tests, but should not be mandatory for bootstrap()
        import micropip  # type: ignore
        from pyodide.ffi import run_sync  # type: ignore

        def _new_urlretrieve(url, filename=None, reporthook=None, data=None):
            if (
                url.startswith("https://")
                and filename is not None
                and not reporthook
                and not data
            ):
                from pyodide.http import pyfetch  # type: ignore

                response = run_sync(pyfetch(url))
                bs = run_sync(response.bytes())
                with open(filename, "wb") as f:
                    f.write(bs)
                return filename, {}
            else:
                return _old_urlretrieve(url, filename, reporthook, data)

        import urllib.request

        _old_urlretrieve = urllib.request.urlretrieve
        urllib.request.urlretrieve = _new_urlretrieve

        # Pyodide has no system fonts. Use the DejaVu fonts shipped with
        # matplotlib, registered under one family with all four faces, and
        # alias the names the tests and examples ask for.
        await micropip.install("matplotlib")

        import matplotlib
        from pathlib import Path

        import build123d.text as _build123d_text

        FontManager = _build123d_text.FontManager

        if _build123d_text.Font_FontMgr.__module__.startswith("nanocct"):
            from nanocct.Font import (  # type: ignore
                Font_FA_Bold,
                Font_FA_BoldItalic,
                Font_FA_Italic,
                Font_FA_Regular,
            )
            from nanocct.Font import Font_SystemFont  # type: ignore
            from nanocct.TCollection import (  # type: ignore
                TCollection_AsciiString,
            )
        else:
            from OCP.Font import (  # type: ignore
                Font_FA_Bold,
                Font_FA_BoldItalic,
                Font_FA_Italic,
                Font_FA_Regular,
                Font_SystemFont,
            )
            from OCP.TCollection import TCollection_AsciiString  # type: ignore

        _font_dir = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
        _dejavu = Font_SystemFont(TCollection_AsciiString("DejaVu Sans"))

        for _aspect, _filename in (
            (Font_FA_Regular, "DejaVuSans.ttf"),
            (Font_FA_Bold, "DejaVuSans-Bold.ttf"),
            (Font_FA_Italic, "DejaVuSans-Oblique.ttf"),
            (Font_FA_BoldItalic, "DejaVuSans-BoldOblique.ttf"),
        ):
            _dejavu.SetFontPath(
                _aspect,
                TCollection_AsciiString(str(_font_dir / _filename)),
            )

        def _register_test_fonts(font_manager) -> None:
            font_manager.RegisterFont(_dejavu, True)

            for _alias in (
                "Arial",
                "build123d",
                "Source Sans 3",
                "Source Sans 3 Black",
                "FreeSerif",
            ):
                font_manager.AddFontAlias(
                    TCollection_AsciiString(_alias),
                    TCollection_AsciiString("DejaVu Sans"),
                )

        _register_test_fonts(FontManager().manager)

        # test_text.py clears the OCCT font database; restore the test fonts
        # whenever build123d re-registers the system fonts.
        _original_register_system_fonts = FontManager.register_system_fonts

        def _register_system_fonts_with_test_fonts(self) -> None:
            _original_register_system_fonts(self)
            _register_test_fonts(self.manager)

        FontManager.register_system_fonts = (
            _register_system_fonts_with_test_fonts
        )

        # The importer tests download two STEP files. Fetch them through
        # bootstrap's fetcher, which works in Pyodide and retries through
        # the CORS proxy, where urllib cannot open HTTPS.
        import io
        import tempfile
        import zipfile

        async def _prefetch_test_assets() -> None:
            _tmp = Path(tempfile.gettempdir())
            _stp1 = _tmp / "as1-oc-214.stp"

            if not _stp1.exists():
                _stp1.write_bytes(
                    await _bootstrap_module._fetch_bytes(
                        "https://raw.githubusercontent.com/tpaviot/"
                        "pythonocc-demos/master/assets/models/as1-oc-214.stp"
                    )
                )

            _stp2 = (
                _tmp
                / "NIST-PMI-STEP-Files"
                / "nist_ctc_02_asme1_ap242-e2.stp"
            )

            if not _stp2.exists():
                _zip_bytes = await _bootstrap_module._fetch_bytes(
                    "https://www.nist.gov/system/files/documents/noindex/"
                    "2024/06/19/NIST-PMI-STEP-Files.zip"
                )

                with zipfile.ZipFile(io.BytesIO(_zip_bytes)) as _zip:
                    _stp2.parent.mkdir(parents=True, exist_ok=True)
                    _stp2.write_bytes(
                        _zip.read(
                            "NIST-PMI-STEP-Files/"
                            "nist_ctc_02_asme1_ap242-e2.stp"
                        )
                    )

        await _prefetch_test_assets()

        # Emscripten cannot fork/exec. build123d's example tests run snippets
        # with `subprocess.run([sys.executable, "-c", code, *args], ...)`, so
        # execute those snippets in-process with their own cwd, argv, path,
        # output capture and viewer-mock cleanup. This mirrors the upstream
        # tools/wasm_subprocess_shim.py from build123d/nanocct.
        def _new_subprocess_run(cmd, *args, **kwargs):
            if not (
                isinstance(cmd, (list, tuple))
                and len(cmd) >= 3
                and cmd[0] == sys.executable
                and cmd[1] == "-c"
            ):
                return _old_subprocess_run(cmd, *args, **kwargs)

            import contextlib
            import gc
            import io
            import subprocess
            import tempfile
            import traceback

            code = cmd[2]
            cwd = kwargs.get("cwd")
            # subprocess.run switches to text mode on any of these.
            text = (
                kwargs.get("text") is True
                or kwargs.get("universal_newlines") is True
                or kwargs.get("encoding") is not None
                or kwargs.get("errors") is not None
            )

            old_cwd = os.getcwd()
            old_argv = sys.argv[:]
            old_path = sys.path[:]
            old_mocks = {
                key: sys.modules.get(key)
                for key in ("ocp_viewer", "ocp_vscode", "tcv_screenshots")
            }
            before_mods = set(sys.modules)
            out = io.StringIO()
            err = io.StringIO()
            namespace = {"__name__": "__main__"}
            return_code = 0

            try:
                sys.argv = ["-c", *cmd[3:]]

                if cwd is not None:
                    os.chdir(cwd)

                if "" not in sys.path[:1]:
                    sys.path.insert(0, "")

                with (
                    contextlib.redirect_stdout(out),
                    contextlib.redirect_stderr(err),
                ):
                    exec(compile(code, "<string>", "exec"), namespace)
            except SystemExit as exc:
                return_code = (
                    exc.code
                    if isinstance(exc.code, int)
                    else (0 if exc.code is None else 1)
                )
            except BaseException:
                traceback.print_exc(file=err)
                return_code = 1
            finally:
                namespace.clear()
                os.chdir(old_cwd)
                sys.argv[:] = old_argv
                sys.path[:] = old_path

                for key, previous in old_mocks.items():
                    if previous is None:
                        sys.modules.pop(key, None)
                    else:
                        sys.modules[key] = previous

                temp_root = os.path.realpath(tempfile.gettempdir())

                for name in set(sys.modules) - before_mods:
                    module_file = getattr(sys.modules.get(name), "__file__", None)

                    if isinstance(module_file, str):
                        real_path = os.path.realpath(module_file)

                        if (
                            real_path.startswith(temp_root)
                            or "/examples/" in real_path
                            or "/docs/" in real_path
                        ):
                            sys.modules.pop(name, None)

                gc.collect()

            stdout_value = out.getvalue()
            stderr_value = err.getvalue()

            if not text:
                stdout_value = stdout_value.encode("utf-8")
                stderr_value = stderr_value.encode("utf-8")

            if kwargs.get("check") and return_code != 0:
                raise subprocess.CalledProcessError(
                    return_code,
                    cmd,
                    output=stdout_value,
                    stderr=stderr_value,
                )

            return subprocess.CompletedProcess(
                cmd,
                return_code,
                stdout=stdout_value,
                stderr=stderr_value,
            )

        import subprocess

        _old_subprocess_run = subprocess.run
        subprocess.run = _new_subprocess_run

    old_cwd = os.getcwd()
    try:
        os.chdir(extracted_dir)

        import pytest  # type: ignore

        exit_code = pytest.main(
            [
                "-vvv",
                "-s",
                "--setup-show",
                "--tb=long",
                # There is no VTK or Jupyter support in the Emscripten environment, so skip those tests there
                "--ignore=tests/test_direct_api/test_jupyter.py",  # build123d <= v0.10.0
                "--ignore=tests/test_direct_api/test_vtk_poly_data.py",  # build123d <= v0.10.0
                # Skip some tests that are known to be flaky or crash in the Emscripten environment, likely due to differences in floating-point behavior, missing threading, or other platform-specific issues. These should be investigated and fixed eventually, but for now this allows us to use tests to catch regressions in the Emscripten environment without being blocked by these known issues.
                # test_tutorials_bicycle_tire rebuilds the whole tire for
                # every step of the tutorial; under Wasm it takes longer than
                # the rest of the suite combined (upstream leaves it out of
                # its wasm wheel tests too).
                "-k=not ("
                "test_tan3_2 or test_set or "
                "(TestCadObjects and test_edge_wrapper_radius) or "
                "(TestFace and test_make_surface) or "
                "TestMaterialGltfExport or "
                "test_double_tangent_arc or "
                "isolated_between_threads or "
                "test_unnamed_component or "
                "test_tutorials_bicycle_tire"
                ")",
            ]
        )

        if exit_code == 0:
            print("All tests passed successfully!")
            return True
        else:
            print("Some tests failed. Check the output above for details.")
            sys.exit(1)
    finally:
        os.chdir(old_cwd)


if __name__ == "__main__":
    import asyncio
    import logging

    # Set up detailed logging, but suppress overly verbose build123d logs
    logging.basicConfig(
        level=logging.DEBUG,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler()],
    )
    # Suppress build123d logs
    logging.getLogger("build123d").setLevel(logging.WARNING)
    logger = logging.getLogger("build123d_test_bootstrap")
    logger.debug("Starting main async test runner...")

    _keepalive = None
    if sys.platform == "emscripten":
        import js
        _keepalive = js.setInterval(js.Function(""), 200)

    try:
        result = asyncio.run(main())
        logger.debug(f"main() returned: {result}")
    except Exception as _e:
        logger.exception("An error occurred during test bootstrap execution.")
        raise
    finally:
        if _keepalive is not None:
            try:
                import js
                js.clearInterval(_keepalive)
            except Exception:
                pass

