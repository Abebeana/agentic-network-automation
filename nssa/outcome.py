"""A lab step is complete with evidence, or it names the failure."""


class DeviceError(ValueError):
    def __init__(self, device, error):
        self.device = device
        self.error = error
        super().__init__(f'{device}: {error}')


class Complete:
    def __init__(self, step, evidence):
        if not isinstance(step, str) or not step:
            raise ValueError('A complete step needs its name.')
        if not isinstance(evidence, dict) or not evidence:
            raise ValueError(f'{step}: a complete step needs evidence.')
        self.step = step
        self.status = 'complete'
        self.evidence = evidence


class Failed:
    def __init__(self, step, error, device=None):
        if not isinstance(step, str) or not step or not isinstance(error, str) or not error.strip():
            raise ValueError('A failed step needs its name and the error.')
        if device is not None and not isinstance(device, str):
            raise ValueError('A device failure needs the device name.')
        self.step = step
        self.device = device
        self.error = error.strip()

    def report(self):
        if self.device:
            return f'{self.step} failed on {self.device}: {self.error}'
        return f'{self.step} failed: {self.error}'
