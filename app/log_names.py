"""Identify site log sources without using delivery names or upload dates."""

import re
from collections import defaultdict
from pathlib import PurePosixPath

VOLUME = re.compile(r"(.+)@([^@/]+)_[0-9]+\.log", re.I)
PROCESS = re.compile(r"c_([^_]+)_.+", re.I)
START = re.compile(r"_\d+_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d$")
STREAM = re.compile(r"inst_(.+)_(?:out|error)-\d+\.log", re.I)
API = re.compile(r"api_log(?:_\d{8}_\d\d-\d\d-\d\d)?\.log", re.I)


def identify(name):
    """Return the process and explicit instance, leaving missing fields empty."""
    if volume := VOLUME.fullmatch(name):
        source, instance = volume.groups()
        process = PROCESS.fullmatch(source)
        return (process[1] if process else START.sub("", source)), instance
    if stream := STREAM.fullmatch(name):
        return stream[1], ""
    if API.fullmatch(name):
        return "api_log", ""
    return "", ""


def assign_instances(rows):
    """Only use siblings within one uploaded archive, including on cache hits."""
    instances = defaultdict(set)
    processes = defaultdict(set)
    companions = []
    for row in rows:
        if row.error:
            continue
        path = PurePosixPath(row.path)
        process, row.instance = identify(path.name)
        if row.instance:
            instances[path.parent].add(row.instance)
            processes[path.parent].add(process.lower())
        elif process:
            companions.append((row, path.parent, process.lower()))

    for row, directory, process in companions:
        if len(instances[directory]) != 1:
            continue
        (instance,) = instances[directory]
        if (
            process == "api_log"
            or process in processes[directory]
            or instance.lower().startswith(process + "-")
        ):
            row.instance = instance
