# Repository Coverage

[Full report](https://htmlpreview.github.io/?https://github.com/meridianlabs-ai/inspect_harbor/blob/python-coverage-comment-action-data/htmlcov/index.html)

| Name                                            |    Stmts |     Miss |   Branch |   BrPart |   Cover |   Missing |
|------------------------------------------------ | -------: | -------: | -------: | -------: | ------: | --------: |
| src/inspect\_harbor/\_\_init\_\_.py             |        4 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/\_\_init\_\_.py    |        0 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/cache.py           |       11 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/compose\_policy.py |      467 |       13 |      244 |       12 |     96% |399-\>398, 568-570, 623, 702, 725, 732, 812, 835, 869, 1008, 1043, 1047 |
| src/inspect\_harbor/\_harbor/converters.py      |      400 |        2 |      222 |        2 |     99% |  715, 782 |
| src/inspect\_harbor/\_harbor/git\_tasks.py      |      185 |       11 |       68 |        5 |     93% |303-305, 315-321, 350, 358, 370, 384 |
| src/inspect\_harbor/\_harbor/hub.py             |      310 |       14 |       84 |        6 |     94% |344-345, 474-478, 548, 552, 561, 696-700, 726 |
| src/inspect\_harbor/\_harbor/local.py           |       32 |        0 |       16 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/models.py          |      288 |        3 |       78 |        7 |     97% |94-\>96, 161, 224-\>226, 262-\>264, 388, 396, 520-\>exit |
| src/inspect\_harbor/\_harbor/paths.py           |       83 |        1 |       14 |        1 |     98% |       115 |
| src/inspect\_harbor/\_harbor/registry.py        |       75 |        5 |       26 |        1 |     94% |91-93, 171-172 |
| src/inspect\_harbor/\_harbor/sandbox\_utils.py  |      141 |        6 |       40 |        2 |     96% |237-238, 358, 367-368, 372 |
| src/inspect\_harbor/\_harbor/scorer.py          |      303 |       14 |       88 |        5 |     95% |195-196, 405, 539-540, 551-552, 652, 707, 722, 733-737, 739 |
| src/inspect\_harbor/\_harbor/setup.py           |       41 |        2 |       10 |        0 |     96% |     80-82 |
| src/inspect\_harbor/\_harbor/solver.py          |       48 |        2 |        8 |        0 |     96% |     91-92 |
| src/inspect\_harbor/\_harbor/task.py            |      153 |       15 |       66 |        5 |     90% |344, 346, 381, 383, 428, 469-480, 502-514 |
| src/inspect\_harbor/\_harbor/task\_dir.py       |      101 |        2 |       42 |        2 |     97% |  150, 152 |
| src/inspect\_harbor/\_harbor/verifier\_plan.py  |      249 |        5 |      100 |        5 |     97% |559, 563, 599, 602, 631 |
| src/inspect\_harbor/\_registry.py               |        5 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_tasks.py                  |      593 |      196 |        0 |        0 |     67% |33, 66, 99, 165, 198, 231, 264, 297, 330, 363, 396, 429, 462, 495, 528, 561, 594, 627, 660, 693, 726, 759, 792, 825, 858, 891, 924, 957, 990, 1023, 1056, 1089, 1122, 1155, 1188, 1221, 1254, 1287, 1320, 1353, 1386, 1419, 1452, 1485, 1518, 1551, 1584, 1617, 1650, 1683, 1716, 1749, 1782, 1815, 1848, 1881, 1914, 1947, 1980, 2013, 2046, 2079, 2112, 2145, 2178, 2211, 2244, 2277, 2310, 2343, 2376, 2409, 2442, 2475, 2508, 2541, 2574, 2607, 2640, 2673, 2706, 2739, 2772, 2805, 2838, 2871, 2904, 2937, 2970, 3003, 3036, 3069, 3102, 3135, 3168, 3201, 3234, 3267, 3300, 3333, 3366, 3399, 3432, 3465, 3498, 3531, 3564, 3597, 3630, 3663, 3696, 3729, 3762, 3795, 3828, 3861, 3894, 3927, 3960, 3993, 4026, 4059, 4092, 4125, 4158, 4191, 4224, 4257, 4290, 4323, 4356, 4389, 4422, 4455, 4488, 4521, 4554, 4587, 4620, 4653, 4686, 4719, 4758, 4791, 4824, 4857, 4890, 4923, 4956, 4989, 5022, 5055, 5088, 5121, 5154, 5187, 5220, 5253, 5286, 5319, 5352, 5385, 5418, 5451, 5484, 5517, 5550, 5583, 5616, 5649, 5682, 5715, 5748, 5781, 5814, 5847, 5880, 5913, 5946, 5979, 6012, 6045, 6078, 6111, 6144, 6177, 6210, 6243, 6276, 6309, 6342, 6375, 6408, 6441, 6474, 6507 |
| src/inspect\_harbor/\_version.py                |       11 |       11 |        0 |        0 |      0% |      3-24 |
| **TOTAL**                                       | **3500** |  **302** | **1106** |   **53** | **92%** |           |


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