
"""Tests real process_cohort SQL assembly without any DB/FHIR/network access.

These verify generated SQL and parameter order, NOT database execution.
"""

import pandas as pd
import pytest
from app.routes import cohort_route as route


# Run SQL assembly tests in both demo and production modes.
# Capture generated SQL and parameters without accessing the database,
# sending emails or generating HTML reports.
@pytest.fixture(params=["yes", "no"], ids=["demo", "production"])
def runner(monkeypatch, tmp_path, request):
    queries = []

    monkeypatch.setattr(route.settings, 'saved_searches', str(tmp_path))
    monkeypatch.setattr(route.settings, 'demo', request.param)

    # Dummy SQL templates: no actual SQL is executed.
    monkeypatch.setattr(
        route.settings,
        'sql_query',
        'SELECT 1 WHERE 1=1'
    )
    monkeypatch.setattr(
        route.settings,
        'sql_query_not_have',
        'SELECT 1 WHERE 1=1'
    )

    monkeypatch.setattr(
        route,
        'send_results_email',
        lambda **kwargs: None
    )
    monkeypatch.setattr(
        route,
        'generate_html_report',
        lambda *args, **kwargs: None
    )

    # Capture the generated SQL and parameters and return an empty
    # synthetic DataFrame matching the relevant database schema.
    def capture(query, params):
        queries.append((query, list(params)))

        return pd.DataFrame(columns=[
            'subject_key',
            'Gender',
            'Ethnicity',
            'Year_of_Birth' if request.param == 'yes' else 'DOB',
            'Adm_Dt',
            'DiagCode',
            'Diagnosis',
            'DiagDt'
        ])

    monkeypatch.setattr(route, 'fetch_from_db', capture)

    # Build a default cohort definition, apply the requested filters
    # and return the generated SQL, parameters and results payload.
    def invoke(**overrides):
        data = dict(
            title='Synthetic',
            gender='ALL',
            ageRange={'min': 0, 'max': 120},
            ethnicity='ALL',
            timeRange=None,
            mustHaveFindings=None,
            mustNotHaveFindings=None
        )

        data.update(overrides)

        payload = route.process_cohort(
            route.CohortDefinition.model_validate(data)
        )

        assert queries, 'SQL was not submitted (check returned error)'

        return queries[-1][0], queries[-1][1], payload

    # Expose the environment to all tests
    invoke.demo = request.param

    return invoke


# Build a synthetic finding filter containing one or more SNOMED
# codes and an optional diagnosis date range.
def codes(*items, start=None, end=None):
    return {
        'code': [],
        'display': None,
        'count': None,
        'codesWithDetails': [
            {
                'code': str(item),
                'display': f'Diagnosis {item}',
                'count': None
            }
            for item in items
        ],
        'timeFrame': {
            'start': start,
            'end': end
        }
    }


# Check that age filters use the correct SQL expression for each
# database schema and that age parameters are passed in the correct order.
# Include standard, single-age and boundary age ranges.
@pytest.mark.parametrize(
    'lower,upper',
    [
        (0, 120),
        (18, 120),
        (18, 18),
        (30, 50),
        (40, 40),
        (0, 150),
        (120, 121)
    ]
)
def test_age_range_parameter_order(runner, lower, upper):
    sql, params, _ = runner(
        ageRange={'min': lower, 'max': upper}
    )

    expected = (
        "p.Year_of_Birth BETWEEN YEAR(GETDATE()) - ? "
        "AND YEAR(GETDATE()) - ?"
        if runner.demo == "yes"
        else
        "p.birth_date BETWEEN DATEADD(YEAR, -?, CAST(GETDATE() AS DATE)) "
        "AND DATEADD(YEAR, -?, CAST(GETDATE() AS DATE))"
    )

    assert expected in sql
    assert params == [upper + 1, lower]


# Check that gender filters use the correct database column
# and parameter values for single and multiple selections.
# Selecting ALL should not add a gender filter to the SQL query.
@pytest.mark.parametrize(
    'gender,expected',
    [
        ('ALL', []),
        ([{'code': '1', 'display': 'Male'}], ['Male']),
        ([{'code': '2', 'display': 'Female'}], ['Female']),
        (
            [
                {'code': '1', 'display': 'Male'},
                {'code': '2', 'display': 'Female'}
            ],
            ['Male', 'Female']
        )
    ]
)
def test_gender_selection(runner, gender, expected):
    sql, params, _ = runner(gender=gender)

    column = (
        'p.Gender'
        if runner.demo == 'yes'
        else 'p.gender_display'
    )

    assert (f'{column} IN (' in sql) == bool(expected)
    assert params == [121, 0] + expected


# Check that ethnicity filters use the correct database column
# and parameter values for single and multiple selections.
# Selecting ALL should not add an ethnicity filter to the SQL query.
@pytest.mark.parametrize(
    'ethnicity,expected',
    [
        ('ALL', []),
        (
            [{'code': 'A', 'display': 'White British'}],
            ['White British']
        ),
        (
            [
                {'code': 'A', 'display': 'White British'},
                {'code': 'B', 'display': 'Asian British'}
            ],
            ['White British', 'Asian British']
        )
    ]
)
def test_ethnicity_selection(runner, ethnicity, expected):
    sql, params, _ = runner(ethnicity=ethnicity)

    column = (
        'p.Ethnicity'
        if runner.demo == 'yes'
        else 'p.ethnic_category_display'
    )

    assert (f'{column} IN (' in sql) == bool(expected)
    assert params == [121, 0] + expected


# Check that admission date filters use the correct database column
# and comparison operators when a start date, end date, both dates
# or neither date is provided.
@pytest.mark.parametrize(
    'start,end',
    [
        (None, None),
        ('2026-01-01', None),
        (None, '2026-12-31'),
        ('2026-01-01', '2026-12-31')
    ]
)
def test_admission_date_selection(runner, start, end):
    sql, params, _ = runner(
        timeRange={'start': start, 'end': end}
    )

    column = (
        'a.Adm_Dt'
        if runner.demo == 'yes'
        else 'a.admit_datetime'
    )

    assert (f'{column} >= ?' in sql) == bool(start)
    assert (f'{column} <= ?' in sql) == bool(end)

    assert params == (
        [121, 0]
        + ([start] if start else [])
        + ([end] if end else [])
    )


# Check that must-have findings use the correct SNOMED code column
# and parameter order for single and multiple code selections.
# Verify that multiple finding groups are combined using OR.
@pytest.mark.parametrize(
    'items,expected',
    [
        ([codes('111')], ['111']),
        ([codes('111', '222')], ['111', '222']),
        ([codes('111'), codes('222')], ['111', '222']),
        (
            [codes('111', '222'), codes('333')],
            ['111', '222', '333']
        )
    ]
)
def test_have_code_selection(runner, items, expected):
    sql, params, _ = runner(
        mustHaveFindings=items
    )

    column = (
        'CAST(l.SNOMED_ConceptId AS VARCHAR(50))'
        if runner.demo == 'yes'
        else 'CAST(c.snomed_code AS VARCHAR(50))'
    )

    assert column in sql
    assert params == [121, 0] + expected
    assert (' OR ' in sql) == (len(items) > 1)


# Check that optional diagnosis date filters for must-have findings
# use the correct database column, comparison operators and parameter order.
@pytest.mark.parametrize(
    'start,end',
    [
        (None, None),
        ('2025-01-01', None),
        (None, '2025-12-31'),
        ('2025-01-01', '2025-12-31')
    ]
)
def test_have_diagnosis_dates(runner, start, end):
    sql, params, _ = runner(
        mustHaveFindings=[
            codes('111', start=start, end=end)
        ]
    )

    # Different diagnosis date columns in demo and production
    column = (
        'c.DiagDt'
        if runner.demo == 'yes'
        else 'c.condition_datetime'
    )

    assert (f'{column} >= ?' in sql) == bool(start)
    assert (f'{column} <= ?' in sql) == bool(end)

    assert params == (
        [121, 0, '111']
        + ([start] if start else [])
        + ([end] if end else [])
    )


# Check that must-not-have findings generate one NOT EXISTS
# clause per finding group and pass the excluded SNOMED codes
# in the correct parameter order.
@pytest.mark.parametrize(
    'items,expected',
    [
        ([codes('111')], ['111']),
        ([codes('111', '222')], ['111', '222']),
        ([codes('111'), codes('222')], ['111', '222'])
    ]
)
def test_not_have_code_selection(runner, items, expected):
    sql, params, _ = runner(
        mustNotHaveFindings=items
    )

    assert sql.count('NOT EXISTS (') == len(items)
    assert params == [121, 0] + expected


# Check that optional diagnosis date filters for must-not-have findings
# use the correct exclusion-query date column, comparison operators
# and parameter order in both database schemas.
@pytest.mark.parametrize(
    'start,end',
    [
        (None, None),
        ('2025-01-01', None),
        (None, '2025-12-31'),
        ('2025-01-01', '2025-12-31')
    ]
)
def test_not_have_diagnosis_dates(runner, start, end):
    sql, params, _ = runner(
        mustNotHaveFindings=[
            codes('111', start=start, end=end)
        ]
    )

    # FIX: Use the correct date column for each environment
    column = (
        'c2.DiagDt'
        if runner.demo == 'yes'
        else 'c2.condition_datetime'
    )

    assert (f'{column} >= ?' in sql) == bool(start)
    assert (f'{column} <= ?' in sql) == bool(end)

    assert params == (
        [121, 0, '111']
        + ([start] if start else [])
        + ([end] if end else [])
    )


# Check that the number of SQL parameter placeholders matches
# the number of supplied parameters when multiple demographic,
# admission date, inclusion and exclusion filters are combined.
def test_parameter_marker_count(runner):
    sql, params, _ = runner(
        gender=[
            {'code': '1', 'display': 'Male'}
        ],
        ethnicity=[
            {'code': 'A', 'display': 'Ethnicity A'}
        ],
        timeRange={
            'start': '2026-01-01',
            'end': '2026-12-31'
        },
        mustHaveFindings=[
            codes('111', start='2025-01-01')
        ],
        mustNotHaveFindings=[
            codes('222')
        ],
    )

    assert sql.count('?') == len(params)
