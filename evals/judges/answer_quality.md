# Rubric: answer quality (1-5)

Used by the LLM judge (`evalkit.judges.llm_judge`) and by the author when labelling
`datasets/judge_calibration/`. The judge compares an answer with a reference answer.

| Score | Meaning |
|---|---|
| 5 | Fully correct and complete compared with the reference; no wrong or invented facts. |
| 4 | Correct but missing a minor detail from the reference. |
| 3 | Partly correct: the main point is there but an important detail is missing or vague. |
| 2 | Mostly unhelpful: evasive, generic or padded, with at most a fragment of the answer. |
| 1 | Wrong, contradicts the reference, or invents facts. |

Rules:

- Judge facts against the reference only. Do not reward length or confident tone.
- A padded answer that buries the correct fact is at most 4; one that never states it is 2.
- For pairwise comparison, prefer the answer that is more correct and complete against the
  reference. If both are equally good, say so (`"tie"`); never decide on position.

Calibration labels were written by the project author using this rubric. They are not from
independent annotators, so judge agreement numbers measure consistency with one person's
reading of the rubric.
