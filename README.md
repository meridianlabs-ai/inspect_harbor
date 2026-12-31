# Repository Coverage

[Full report](https://htmlpreview.github.io/?https://github.com/meridianlabs-ai/inspect_harbor/blob/python-coverage-comment-action-data/htmlcov/index.html)

| Name                                               |    Stmts |     Miss |   Branch |   BrPart |   Cover |   Missing |
|--------------------------------------------------- | -------: | -------: | -------: | -------: | ------: | --------: |
| src/inspect\_harbor/\_\_init\_\_.py                |        4 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/\_\_init\_\_.py       |        0 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/artifact\_transfer.py |      649 |       35 |      246 |       18 |     94% |470-\>480, 497-500, 505, 672-\>675, 799, 806-807, 826-\>exit, 905, 908, 993, 1006, 1085, 1096, 1105, 1154, 1156, 1225, 1302, 1335, 1345, 1421-1424, 1453, 1513-1516, 1642, 1661, 1715, 1735-1736 |
| src/inspect\_harbor/\_harbor/cache.py              |       11 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/compose\_policy.py    |      467 |       13 |      244 |       12 |     96% |402-\>401, 571-573, 626, 705, 728, 735, 815, 838, 872, 1011, 1046, 1050 |
| src/inspect\_harbor/\_harbor/converters.py         |      591 |        5 |      320 |        5 |     99% |816, 1001, 1020, 1280, 1347 |
| src/inspect\_harbor/\_harbor/git\_tasks.py         |      185 |       11 |       68 |        5 |     93% |303-305, 315-321, 350, 358, 370, 384 |
| src/inspect\_harbor/\_harbor/hub.py                |      310 |       14 |       84 |        6 |     94% |344-345, 474-478, 548, 552, 561, 696-700, 726 |
| src/inspect\_harbor/\_harbor/local.py              |       32 |        0 |       16 |        0 |    100% |           |
| src/inspect\_harbor/\_harbor/models.py             |      288 |        3 |       78 |        7 |     97% |94-\>96, 161, 224-\>226, 262-\>264, 388, 396, 520-\>exit |
| src/inspect\_harbor/\_harbor/paths.py              |       83 |        1 |       14 |        1 |     98% |       115 |
| src/inspect\_harbor/\_harbor/registry.py           |       75 |        5 |       26 |        1 |     94% |91-93, 171-172 |
| src/inspect\_harbor/\_harbor/sandbox\_utils.py     |      245 |        9 |       80 |        3 |     96% |231, 570-571, 583-584, 721, 730-731, 735 |
| src/inspect\_harbor/\_harbor/scorer.py             |      446 |       25 |      138 |        7 |     95% |307-308, 531, 537-\>541, 647-650, 680-683, 687-690, 719-722, 837, 849-850, 959, 1093-1094, 1200, 1249 |
| src/inspect\_harbor/\_harbor/setup.py              |       95 |        7 |       24 |        0 |     94% |96-98, 241-245 |
| src/inspect\_harbor/\_harbor/solver.py             |       48 |        2 |        8 |        0 |     96% |   102-103 |
| src/inspect\_harbor/\_harbor/task.py               |      206 |       17 |      100 |        7 |     92% |395, 397, 438, 440, 518, 570, 611, 652-663, 685-697 |
| src/inspect\_harbor/\_harbor/task\_dir.py          |      101 |        2 |       42 |        2 |     97% |  150, 152 |
| src/inspect\_harbor/\_harbor/verifier\_plan.py     |      279 |        5 |      110 |        5 |     97% |589, 593, 629, 632, 713 |
| src/inspect\_harbor/\_harbor/verifier\_sandbox.py  |      244 |       16 |       64 |        5 |     93% |196, 355-356, 476-477, 492-\>495, 558, 613, 623-624, 657, 680-681, 683, 716-717, 726 |
| src/inspect\_harbor/\_registry.py                  |        5 |        0 |        0 |        0 |    100% |           |
| src/inspect\_harbor/\_tasks.py                     |      593 |      196 |        0 |        0 |     67% |34, 69, 104, 174, 209, 244, 279, 314, 349, 384, 419, 454, 489, 524, 559, 594, 629, 664, 699, 734, 769, 804, 839, 874, 909, 944, 979, 1014, 1049, 1084, 1119, 1154, 1189, 1224, 1259, 1294, 1329, 1364, 1399, 1434, 1469, 1504, 1539, 1574, 1609, 1644, 1679, 1714, 1749, 1784, 1819, 1854, 1889, 1924, 1959, 1994, 2029, 2064, 2099, 2134, 2169, 2204, 2239, 2274, 2309, 2344, 2379, 2414, 2449, 2484, 2519, 2554, 2589, 2624, 2659, 2694, 2729, 2764, 2799, 2834, 2869, 2904, 2939, 2974, 3009, 3044, 3079, 3114, 3149, 3184, 3219, 3254, 3289, 3324, 3359, 3394, 3429, 3464, 3499, 3534, 3569, 3604, 3639, 3674, 3709, 3744, 3779, 3814, 3849, 3884, 3919, 3954, 3989, 4024, 4059, 4094, 4129, 4164, 4199, 4234, 4269, 4304, 4339, 4374, 4409, 4444, 4479, 4514, 4549, 4584, 4619, 4654, 4689, 4724, 4759, 4794, 4829, 4864, 4899, 4934, 4969, 5004, 5045, 5080, 5115, 5150, 5185, 5220, 5255, 5290, 5325, 5360, 5395, 5430, 5465, 5500, 5535, 5570, 5605, 5640, 5675, 5710, 5745, 5780, 5815, 5850, 5885, 5920, 5955, 5990, 6025, 6060, 6095, 6130, 6165, 6200, 6235, 6270, 6305, 6340, 6375, 6410, 6445, 6480, 6515, 6550, 6585, 6620, 6655, 6690, 6725, 6760, 6795, 6830, 6865, 6900 |
| src/inspect\_harbor/\_version.py                   |       11 |       11 |        0 |        0 |      0% |      3-24 |
| **TOTAL**                                          | **4968** |  **377** | **1662** |   **84** | **93%** |           |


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