---
description: A test worker of the real tests. It counts slowly, one command per number, so its screen keeps changing.
skills: [file]
model: haiku
effort: low
---

# Work

Count slowly from the number your message gives, or from 1. For each number run exactly one command, `sleep 4; echo <number>`, then go on with the next number. Never put two numbers in one command, and write nothing between the commands. Go on until 1000.

# How to end a turn

Only after 1000: add one Work log entry, then end with `vahtovik turn finished`, with `--importance low` and a one-sentence `--summary`.
