from io import StringIO

from rich.console import Console

from novavision.logger import ConsoleLogger


def test_print_stream_during_loading_keeps_docker_lines_separate():
    buf = StringIO()
    logger = ConsoleLogger()
    logger.console = Console(
        file=buf,
        force_terminal=True,
        width=80,
        color_system=None,
        highlight=False,
        no_color=True,
    )
    docker_lines = [
        "#20 DONE 92.1s",
        "#17 [diginova-redis 6/7] RUN pip install --no-cache-dir -r requirements.prod",
    ]

    with logger.loading("Building server") as loading:
        assert loading.progress is not None
        assert loading.progress.console is logger.console
        for line in docker_lines:
            logger.print_stream(line)

    assert logger._active_loading is None
    output = buf.getvalue()
    for line in docker_lines:
        assert line in output
    for rendered in output.splitlines():
        if any(line in rendered for line in docker_lines):
            assert "Building server" not in rendered


def test_note_uses_gray_instead_of_dim():
    buf = StringIO()
    logger = ConsoleLogger()
    logger.console = Console(
        file=buf,
        force_terminal=True,
        width=80,
        color_system="standard",
        highlight=False,
        no_color=False,
    )
    logger.note("1 server on another host is not shown.")
    output = buf.getvalue()
    assert "1 server on another host is not shown." in output
    assert "\x1b[90m" in output
    assert "\x1b[2m" not in output


def test_print_stream_without_loading_uses_console():
    buf = StringIO()
    logger = ConsoleLogger()
    logger.console = Console(
        file=buf,
        force_terminal=False,
        width=80,
        color_system=None,
        highlight=False,
        no_color=True,
    )
    logger.print_stream("#20 DONE 92.1s")
    assert "#20 DONE 92.1s" in buf.getvalue()


def test_ask_index_stops_when_input_is_closed(monkeypatch):
    # update/start server without --id asks which server; run from a script with no stdin, the prompt read EOF
    # forever ("Please enter a number." at full CPU) instead of failing.
    import pytest
    from rich.prompt import IntPrompt

    logger = ConsoleLogger()
    logger.console = Console(file=StringIO(), no_color=True)
    calls = []

    class AskedAgain(BaseException):
        """Not an Exception, so the prompt loop cannot swallow it."""

    def closed_input(*args, **kwargs):
        calls.append(1)
        if len(calls) > 3:
            raise AskedAgain("asked again after the input was closed")
        raise EOFError

    monkeypatch.setattr(IntPrompt, "ask", closed_input)

    with pytest.raises(EOFError):
        logger.ask_index("Select a server", 2)
    assert len(calls) == 1
