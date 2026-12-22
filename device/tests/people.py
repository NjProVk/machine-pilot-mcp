"""Who sits at the device in a test, and the device program running beside it."""

import threading

import machine_pilot_device as device


class Someone(device.Person):
    """Answers the questions in the order given. An answer can be a function that waits for something first."""

    def __init__(self, *answers, present=True):
        self.answers, self.here = list(answers), present
        self.lines, self.questions = [], []

    def present(self):
        return self.here

    def say(self, text=""):
        self.lines.append(text)

    tell = say

    def ask(self, question, interrupted):
        self.questions.append(question)
        answer = self.answers.pop(0)
        return answer(interrupted) if callable(answer) else answer

    @property
    def text(self):
        return "\n".join(self.lines + self.questions)


def thinking(interrupted):
    """Has not answered yet; the question goes away by itself."""
    for _ in range(300):
        why = interrupted()
        if why:
            raise device.Interrupted(why)
        threading.Event().wait(0.05)
    raise AssertionError("nothing interrupted the question")


class Running:
    """A call on the device, in a thread of its own."""

    def __init__(self, call):
        self.value = self.error = None
        self.thread = threading.Thread(target=self._run, args=(call,), daemon=True)
        self.thread.start()

    def _run(self, call):
        try:
            self.value = call()
        except Exception as exc:
            self.error = exc

    def end(self, wait=20):
        self.thread.join(wait)
        assert not self.thread.is_alive(), "still running"
        return self
