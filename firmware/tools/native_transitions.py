"""Stock 1 MHz input changes shared by the sealed runner and native worker."""

from itertools import permutations

INPUTS = {
    "adc": ("adc", 8),
    "gpio8": ("gpio", 8),
    "gpio16": ("gpio", 16),
    "adc+gpio8": ("combined", 8),
    "adc+gpio16": ("combined", 16),
}


def transition_cases():
    return [
        {"transition": [source, destination], "pass": iteration}
        for iteration in (1, 2)
        for source, destination in permutations(INPUTS, 2)
    ]


def transition_cell(name):
    streams, width = INPUTS[name]
    return {
        "source": "hardware",
        "streams": streams,
        "width": width,
        "codecs": "raw",
        "rate_profile": 4,
        "gpio_rate_hz": 1_000_000,
    }
