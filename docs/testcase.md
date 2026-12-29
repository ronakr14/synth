# `testcase`

```
synth testcase -c <client> -ft <filetype> -p <product> [-ph <pharmcode>] [-f]
```

Writes `clients/<client>/testcase/<PH>_<ft>_<prod>_validation.txt` (`TCID|Category|Field|Rule_Violated|Expected_Result`) from the complete inbound metadata file. Required by `generate -tc validation` and `-tc schema`. `generate` reads values back from the `Rule_Violated` text, so a template changed in `testcase_rules.py` must also be changed in `generate_testcase.py` (a test checks this).

## How cases are produced
Most cases are generated **in code** (`services/testcase_rules.py`), not by the LLM:

| Category | Source |
|---|---|
| DATATYPE, DATALENGTH | `datatype` (`string(25)`, `integer(3)`, `decimal(5,2)`) |
| DATAFORMAT | `dataformat`: `yyyymmdd`, `yyyymmddhhmmss`, `#####.##` style, `N-Digit ZIP` / `N-Digit number`. An unknown format logs a warning and gets no cases. |
| ALLOWED_VALUES | `allowed_values`: one PASS per value plus case, space, near-miss, foreign-list and over-length variants. For `Status`/`Substatus` the values come from `patient_journey.txt` (pharmcode ALL or the file's; blank code columns fall back to the status/substatus names). |
| CONDITIONAL_RULE | Free-text `rules` notes. `Required when <Field> = <V>.` and `No special characters.` are handled in code; informational notes (`From ...`, `Comma seperated list`, `NCPDP ...`) are skipped; the remaining notes go to the LLM in batches of 5 (`master_files/testcases/validation_rules.txt`, at most 6 cases per field). |

The LLM is only used for the last row. If a rules request fails, those fields get no conditional cases (warning logged) and the run continues. If no note needs the LLM, no LLM settings are needed.
`master_files/testcases/validation.txt` is the original all-LLM spec and is no longer read.
