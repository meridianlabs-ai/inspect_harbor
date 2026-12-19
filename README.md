# Repository Coverage

[Full report](https://htmlpreview.github.io/?https://github.com/meridianlabs-ai/inspect_harbor/blob/python-coverage-comment-action-data/htmlcov/index.html)

| Name                                           |    Stmts |     Miss |   Branch |   BrPart |   Cover |   Missing |
|----------------------------------------------- | -------: | -------: | -------: | -------: | ------: | --------: |
| src/inspect\_harbor/\_\_init\_\_.py            |        4 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/\_\_init\_\_.py   |        0 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/cache.py          |       11 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/converters.py     |      323 |        4 |      186 |        4 |     98% |466, 469, 616, 625 |
| src/inspect\_harbor/\_harbor/git\_tasks.py     |      136 |       18 |       48 |        7 |     84% |55, 148-152, 159-168, 193, 201, 213, 217, 227 |
| src/inspect\_harbor/\_harbor/hub.py            |      302 |       15 |       82 |        6 |     94% |189, 342-343, 472-476, 546, 550, 559, 678-682, 708 |
| src/inspect\_harbor/\_harbor/local.py          |       32 |        0 |       16 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/models.py         |      240 |        2 |       60 |        6 |     97% |90-\>92, 157, 227-\>229, 265-\>267, 316, 429-\>exit |
| src/inspect\_harbor/\_harbor/paths.py          |       78 |        1 |       14 |        1 |     98% |       115 |
| src/inspect\_harbor/\_harbor/registry.py       |       74 |        5 |       26 |        1 |     94% |90-92, 166-167 |
| src/inspect\_harbor/\_harbor/sandbox\_utils.py |       81 |        6 |       22 |        2 |     92% |148-149, 184, 193-194, 198 |
| src/inspect\_harbor/\_harbor/scorer.py         |      299 |       14 |       88 |        5 |     95% |195-196, 371, 505-506, 517-518, 618, 673, 688, 699-703, 705 |
| src/inspect\_harbor/\_harbor/setup.py          |       41 |        2 |       10 |        0 |     96% |     80-82 |
| src/inspect\_harbor/\_harbor/solver.py         |       32 |        2 |        6 |        0 |     95% |     42-43 |
| src/inspect\_harbor/\_harbor/task.py           |      149 |       20 |       66 |        6 |     87% |322, 324, 362, 364, 404-409, 426, 446-463, 483-495 |
| src/inspect\_harbor/\_harbor/task\_dir.py      |      101 |        2 |       42 |        2 |     97% |  148, 150 |
| src/inspect\_harbor/\_registry.py              |        5 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_tasks.py                 |      587 |      194 |        0 |        0 |     67% |32, 63, 94, 156, 187, 218, 249, 280, 311, 342, 373, 404, 435, 466, 497, 528, 559, 590, 621, 652, 683, 714, 745, 776, 807, 838, 869, 900, 931, 962, 993, 1024, 1055, 1086, 1117, 1148, 1179, 1210, 1241, 1272, 1303, 1334, 1365, 1396, 1427, 1458, 1489, 1520, 1551, 1582, 1613, 1644, 1675, 1706, 1737, 1768, 1799, 1830, 1861, 1892, 1923, 1954, 1985, 2016, 2047, 2078, 2109, 2140, 2171, 2202, 2233, 2264, 2295, 2326, 2357, 2388, 2419, 2450, 2481, 2512, 2543, 2574, 2605, 2636, 2667, 2698, 2729, 2760, 2791, 2822, 2853, 2884, 2915, 2946, 2977, 3008, 3039, 3070, 3101, 3132, 3163, 3194, 3225, 3256, 3287, 3318, 3349, 3380, 3411, 3442, 3473, 3504, 3535, 3566, 3597, 3628, 3659, 3690, 3721, 3752, 3783, 3814, 3845, 3876, 3907, 3938, 3969, 4000, 4031, 4062, 4093, 4124, 4155, 4186, 4217, 4248, 4279, 4310, 4341, 4372, 4403, 4434, 4471, 4502, 4533, 4564, 4595, 4626, 4657, 4688, 4719, 4750, 4781, 4812, 4843, 4874, 4905, 4936, 4967, 4998, 5029, 5060, 5091, 5122, 5153, 5184, 5215, 5246, 5277, 5308, 5339, 5370, 5401, 5432, 5463, 5494, 5525, 5556, 5587, 5618, 5649, 5680, 5711, 5742, 5773, 5804, 5835, 5866, 5897, 5928, 5959, 5990, 6021, 6052 |
| src/inspect\_harbor/\_version.py               |       11 |       11 |        0 |        0 |      0% |      3-24 |
| **TOTAL**                                      | **2506** |  **296** |  **666** |   **40** | **89%** |           |


## Setup coverage badge

Below are examples of the badges you can use in your main branch `README` file.

### Direct image

[![Coverage badge](https://raw.githubusercontent.com/meridianlabs-ai/inspect_harbor/python-coverage-comment-action-data/badge.svg)](https://htmlpreview.github.io/?https://github.com/meridianlabs-ai/inspect_harbor/blob/python-coverage-comment-action-data/htmlcov/index.html)

This is the one to use if your repository is private or if you don't want to customize anything.

### [Shields.io](https://shields.io) Json Endpoint

[![Coverage badge](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/meridianlabs-ai/inspect_harbor/python-coverage-comment-action-data/endpoint.json)](https://htmlpreview.github.io/?https://github.com/meridianlabs-ai/inspect_harbor/blob/python-coverage-comment-action-data/htmlcov/index.html)

Using this one will allow you to [customize](https://shields.io/endpoint) the look of your badge.
It won't work with private repositories. It won't be refreshed more than once per five minutes.

### [Shields.io](https://shields.io) Dynamic Badge

[![Coverage badge](https://img.shields.io/badge/dynamic/json?color=brightgreen&label=coverage&query=%24.message&url=https%3A%2F%2Fraw.githubusercontent.com%2Fmeridianlabs-ai%2Finspect_harbor%2Fpython-coverage-comment-action-data%2Fendpoint.json)](https://htmlpreview.github.io/?https://github.com/meridianlabs-ai/inspect_harbor/blob/python-coverage-comment-action-data/htmlcov/index.html)

This one will always be the same color. It won't work for private repos. I'm not even sure why we included it.

## What is that?

This branch is part of the
[python-coverage-comment-action](https://github.com/marketplace/actions/python-coverage-comment)
GitHub Action. All the files in this branch are automatically generated and may be
overwritten at any moment.