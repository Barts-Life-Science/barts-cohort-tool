# -*- coding: utf-8 -*-
"""
Created on Mon May 11 15:35:05 2026

@author: c_piazzese
"""

from fastapi import APIRouter 
from fastapi import BackgroundTasks
from pydantic import BaseModel
from typing import List, Union, Optional
import pyodbc
from app.config import settings
import app.services.fhir_client as fhir_client
from fastapi.concurrency import run_in_threadpool
from datetime import datetime
import pandas as pd
import os
import json
from pathlib import Path
import math
import traceback
from app.services.cohort_worker import get_queue
from app.config import settings
import time


# from app.services.report_utils import generate_report
from app.services.email_utils import send_results_email
from app.services.email_utils import generate_html_report

router = APIRouter()
client = fhir_client.FHIRClient()

@router.get("/config")
def get_config():
    return {
        "demo": settings.demo == "yes"
    }

# Database connection function
def get_db_connection(max_retries=5, timeout=60, retry_delay=15):

    for attempt in range(1, max_retries + 1):

        try:
            print(
                f">>> CONNECTING TO SQL SERVER "
                f"(Attempt {attempt}/{max_retries})"
            )

            conn = pyodbc.connect(
                settings.dw_connection,
                timeout=timeout
            )

            print(">>> Connected to SQL Server successfully!")

            return conn

        except pyodbc.Error as e:

            error_message = str(e)
            sql_state = str(e.args[0]) if e.args else ""

            is_transient = (
                sql_state in ("HYT00", "HYT01", "08001", "08S01")
                or "(40613)" in error_message
                or "(40197)" in error_message
            )

            print(f">>> DATABASE CONNECTION FAILED: {e}")

            if not is_transient or attempt == max_retries:
                print(">>> DATABASE CONNECTION ABORTED")
                raise

            print(
                f">>> Retrying connection in "
                f"{retry_delay} seconds..."
            )

            time.sleep(retry_delay)

# Pydantic models
class AgeRange(BaseModel):
    min: int
    max: int

class CodeEntry(BaseModel):
    code: str
    display: Optional[str]

class TimeRange(BaseModel):
    start: Optional[str] = None
    end: Optional[str] = None
    
class CodeDetail(BaseModel):
    code: str
    display: Optional[str]
    count: Optional[int]
    codeType: Optional[str] = None
    timeFrame: Optional[TimeRange] = None

class FindingItem(BaseModel):
    code: List[CodeEntry]
    display: Optional[str]
    count: Optional[int]
    codesWithDetails: Optional[List[CodeDetail]]
    timeFrame: Optional[TimeRange] = None


class CohortDefinition(BaseModel):
    title: str
    email: Optional[str] = None
    gender: Union[str, List[CodeEntry]]
    ageRange: AgeRange
    ethnicity: Union[str, List[CodeEntry]]
    timeRange: Optional[TimeRange]
    mustHaveFindings: Optional[List[FindingItem]]
    mustNotHaveFindings: Optional[List[FindingItem]]

# Helper function to fetch SNOMED display name
def get_snomed_display(code: str) -> str:
    try:
        snomed_display = client.search_snomed(code, "", 1)
        return snomed_display.get('entry', [{}])[0].get('resource', {}).get('display', 'Unknown')
    except Exception as e4:
        print(f"Error fetching SNOMED display for {code}: {e4}")
        return 'Unknown'
    
def fetch_from_db(query, params):
    """
    Synchronous function to run a SQL query and return a DataFrame.
    """
    df = pd.DataFrame()
    conn = get_db_connection()
    if conn:
        try:
            cursor = conn.cursor()

            print(">>> STARTING SQL QUERY")
            cursor.execute(query, params)
            
            print(">>> SQL EXECUTE FINISHED - FETCHING RESULTS")
            
            columns = [col[0] for col in cursor.description]
            
            batch_size = 500
            batches = []
            total_rows = 0
            batch_number = 0
            
            while True:
            
                batch_number += 1
            
                # print(f">>> About to fetch batch {batch_number}")
            
                rows = cursor.fetchmany(batch_size)
            
                print(
                    f">>> Batch {batch_number} returned {len(rows)} rows"
                )
            
                if not rows:
                    break
            
                batch_df = pd.DataFrame.from_records(
                    rows,
                    columns=columns
                )
            
                batches.append(batch_df)
            
                total_rows += len(rows)
            
                print(f">>> Fetched {total_rows:,} rows")
            
            print(f">>> FETCH COMPLETE - {total_rows:,} rows")
            
            if batches:
                print(">>> COMBINING BATCHES")
                df = pd.concat(batches, ignore_index=True)
            else:
                df = pd.DataFrame(columns=columns)
            
            print(f">>> DATAFRAME COMPLETE")
             
                                
        except Exception as e5:
            print(">>> SQL QUERY FAILED:", e5)
            traceback.print_exc()
            raise

        finally:
            print(">>> CLOSING SQL CONNECTION")
            cursor.close()
            conn.close()
    return df


def anonymise_count(value, threshold=10):
    """
    # Apply disclosure control:
    # - counts < 10 are set to 0
    # - counts >= 10 are rounded to the nearest 10
    """
    
    if value < threshold:
        return 0
    return round(value / 10) * 10



def process_cohort(cohort_definition: CohortDefinition):
    try:
        datetime_mail = datetime.now().strftime("%d %B %Y, %H:%M")
        datetime_title = datetime_mail.replace(",", "").replace(":", "_").replace(" ", "_")

        output_folder = settings.saved_searches
        
        filename = os.path.join(output_folder, f"{cohort_definition.title.replace(' ', '_')}_selected_criteria_{datetime_title}.json")

        # Save definition as JSON
        with open(filename, "w") as f:
            json.dump(cohort_definition.model_dump(), f, indent=4, allow_nan=True)

        # Extract demographics
        displays_gender = []
        if cohort_definition.gender != 'ALL':
            displays_gender = [entry.display for entry in cohort_definition.gender]
            
        displays_ethnicity = []
        if cohort_definition.ethnicity != 'ALL':
            displays_ethnicity = [entry.display for entry in cohort_definition.ethnicity]

        minAge = cohort_definition.ageRange.min
        maxAge = cohort_definition.ageRange.max
        start_date = cohort_definition.timeRange.start if cohort_definition.timeRange else None
        end_date = cohort_definition.timeRange.end if cohort_definition.timeRange else None

        # Build gender/ethnicity lists
        gender = cohort_definition.gender
        if isinstance(gender, str):
            gender_list = [{"code": gender, "display": gender}]
        else:
            gender_list = [{"code": item.code, "display": item.display} for item in gender]

        ethnicity = cohort_definition.ethnicity
        if isinstance(ethnicity, str):
            ethnicity_list = [{"code": ethnicity, "display": ethnicity}]
        else:
            ethnicity_list = [{"code": item.code, "display": item.display} for item in ethnicity]

        # Must-have & must-not-have codes
        musthaveSnomedCodes = set()
        musthave_filters = []

        if cohort_definition.mustHaveFindings:
            for item in cohort_definition.mustHaveFindings:
                codes = []

                if item.codesWithDetails:
                    for detail in item.codesWithDetails:
                        if detail.code:
                            codes.append(detail.code)
                            musthaveSnomedCodes.add(detail.code)

                if codes:
                    musthave_filters.append({
                        "codes": codes,
                        "start": item.timeFrame.start if item.timeFrame else None,
                        "end": item.timeFrame.end if item.timeFrame else None,
                    })

        mustNOThaveDiagnosisDetails = []
        mustNOThaveSnomedCodes = []
        mustNOT_filters = []

        if cohort_definition.mustNotHaveFindings:
            for item in cohort_definition.mustNotHaveFindings:
                codes = []

                if item.codesWithDetails:
                    for detail in item.codesWithDetails:
                        if detail.code:
                            codes.append(detail.code)
                            mustNOThaveSnomedCodes.append(detail.code)

                        if detail.display:
                            mustNOThaveDiagnosisDetails.append({
                                "code": str(detail.code),
                                "diagnosis": detail.display,
                                "codeType": detail.codeType or "Child code",
                                "timeFrame": {
                                    "start": detail.timeFrame.start if detail.timeFrame else (
                                        item.timeFrame.start if item.timeFrame else None
                                    ),
                                    "end": detail.timeFrame.end if detail.timeFrame else (
                                        item.timeFrame.end if item.timeFrame else None
                                    ),
                                },
                            })

                if codes:
                    mustNOT_filters.append({
                        "codes": codes,
                        "start": item.timeFrame.start if item.timeFrame else None,
                        "end": item.timeFrame.end if item.timeFrame else None,
                    })
                    
        # Base SELECT and JOIN statements
        base_query = settings.sql_query
        
        # Build WHERE conditions and parameters
        where_conditions = []
        params = []
        
        # -----------------------------
        # Mandatory: age
        # -----------------------------
        if settings.demo == 'yes':
            where_conditions.append(
                "p.Year_of_Birth BETWEEN YEAR(GETDATE()) - ? AND YEAR(GETDATE()) - ?"
            )            
        
        if settings.demo == 'no':
            where_conditions.append(
                "p.birth_date BETWEEN DATEADD(YEAR, -?, CAST(GETDATE() AS DATE)) AND DATEADD(YEAR, -?, CAST(GETDATE() AS DATE))"
            )
        params.extend([maxAge + 1, minAge])
        
        
        # -----------------------------
        # Optional: gender
        # -----------------------------
        if displays_gender:
            placeholders_gender = ', '.join(['?'] * len(displays_gender))
            if settings.demo == 'yes':
                where_conditions.append(f"p.Gender IN ({placeholders_gender})")
                
            if settings.demo == 'no':
                where_conditions.append(f"p.gender_display IN ({placeholders_gender})")
            params.extend(displays_gender)
        
        # -----------------------------
        # Optional: ethnicity
        # -----------------------------
        if displays_ethnicity:
            placeholders_ethnicity = ', '.join(['?'] * len(displays_ethnicity))
            if settings.demo == 'yes':
                where_conditions.append(f"p.Ethnicity IN ({placeholders_ethnicity})")
                
            if settings.demo == 'no':
                where_conditions.append(f"p.ethnic_category_display IN ({placeholders_ethnicity})")
                
            params.extend(displays_ethnicity)

        # -----------------------------
        # Optional: admission start
        # -----------------------------
        if start_date:
            if settings.demo == 'yes':
                where_conditions.append("a.Adm_Dt >= ?")
                
            if settings.demo == 'no':
                where_conditions.append("a.admit_datetime >= ?")
            
            params.append(start_date)
            
        # -----------------------------
        # Optional: admission end
        # -----------------------------
        if end_date:
            if settings.demo == 'yes':
                where_conditions.append("a.Adm_Dt <= ?") 
                
            if settings.demo == 'no':
                where_conditions.append("a.admit_datetime <= ?") 
                
                   
            params.append(end_date)
            

        
        if musthave_filters:
            have_blocks = []
        
            for f in musthave_filters:
        
                conditions = []
        
                placeholders = ", ".join(
                    ["?"] * len(f["codes"])
                )
        
                # Filter the SNOMED code being returned by the main query
                if settings.demo == 'yes':
                    conditions.append(
                        f"""
                        CAST(l.SNOMED_ConceptId AS VARCHAR(50))
                        IN ({placeholders})
                        """
                    )
                    
                if settings.demo == 'no':
                    conditions.append(
                        f"""
                        CAST(c.snomed_code AS VARCHAR(50))
                        IN ({placeholders})
                        """
                    )
        
                params.extend(f["codes"])
        
                # Optional diagnosis start date
                if f["start"]:
                    if settings.demo == 'yes':
                        conditions.append("c.DiagDt >= ?")
                        
                    if settings.demo == 'no':
                        conditions.append("c.condition_datetime >= ?")
                    params.append(f["start"])
        
                # Optional diagnosis end date
                if f["end"]:
                    if settings.demo == 'yes':
                        conditions.append("c.DiagDt <= ?")
                        
                    if settings.demo == 'no':
                        conditions.append("c.condition_datetime <= ?")
                    params.append(f["end"])
        
                have_blocks.append(
                    "(" + " AND ".join(conditions) + ")"
                )
        
            where_conditions.append(
                "(" + " OR ".join(have_blocks) + ")"
            )
            
            
        if mustNOT_filters:
            for f in mustNOT_filters:
        
                conditions = []
        
                placeholders = ", ".join(
                    ["?"] * len(f["codes"])
                )
                
                if settings.demo == 'yes':
                    conditions.append(
                        f"""
                        CAST(l2.SNOMED_ConceptId AS VARCHAR(50))
                        IN ({placeholders})
                        """
                    )
                
                if settings.demo == 'no':                    
                    conditions.append(
                        f"""
                        CAST(c2.snomed_code AS VARCHAR(50))
                        IN ({placeholders})
                        """
                    )
            
                params.extend(f["codes"])
                
                if f["start"]:
                    
                    if settings.demo == 'yes': 
                        conditions.append("c2.DiagDt >= ?")
                    
                    if settings.demo == 'no': 
                        conditions.append("c2.condition_datetime >= ?")
                        
                        
                    params.append(f["start"])
        
                if f["end"]:
                    
                    if settings.demo == 'yes': 
                        conditions.append("c2.DiagDt <= ?")
                    
                    if settings.demo == 'no': 
                        conditions.append("c2.condition_datetime <= ?")
                        
                    params.append(f["end"])    
        
                where_conditions.append(
                    f"""
                    NOT EXISTS (
                        {settings.sql_query_not_have}
                        AND {' AND '.join(conditions)}
                    )
                    """
                )
        
        # Build final WHERE clause
        if settings.demo == 'yes': 
            where_clause = " AND ".join(where_conditions)
        
        if settings.demo == 'no': 
            where_clause = " AND ".join(where_conditions)
        
        
        final_query = f"""
            {base_query}
            AND {where_clause}
        """

        # print('final query')
        # print(final_query)
        
        # print('params')
        # print(params)
        
        # Saving query 
        filename_query = os.path.join(output_folder, f"{cohort_definition.title.replace(' ', '_')}_final_query_{datetime_title}.json")

        with open(filename_query, "w", encoding="utf-8") as f:
            f.write(final_query)
            
        # # ==========================
        # # TEMPORARY EXCEPTION TEST
        # # ==========================
        # raise Exception("TEST: forced processing failure")
        
        # Run the query
        # df_results = pd.DataFrame()
        df_results = fetch_from_db(final_query, params) 
                
        # print(">>> DATAFRAME SHAPE:", df_results.shape)
        # print(">>> DATAFRAME COLUMNS:", df_results.columns.tolist())
        # print(">>> DATAFRAME EMPTY:", df_results.empty)
        
        if "subject_key" not in df_results.columns:
            raise ValueError(
                f"Missing subject_key column. "
                f"Available columns: {df_results.columns.tolist()}"
            )
            
        # Total patients
        total_patients = df_results["subject_key"].nunique()
        
        print("Total patients")
        print(total_patients)
        
        # Adding any included diagnoses with the count of zero
        # Group by Diagnosis from df_results
        if not df_results.empty:
            # Ensure DiagCode is string
            df_results["DiagCode"] = df_results["DiagCode"].astype(str)
            
            # Aggregate counts
            diag_counts = df_results.groupby("DiagCode")["subject_key"].nunique().to_dict()
        else:
            diag_counts = {}

        
        diagnoses_included = []
        admission_granularity = "monthly"
        
        total_admissions = 0
        total_findings = 0 if musthaveSnomedCodes else None
        
        imd_counts = []
        
        # Apply disclosure control: if <10, return 0
        if total_patients < 10:
            total_patients = 0
            total_admissions = 0
            total_findings = 0
            
            gender_counts, age_groups, ethnicity_counts, imd_counts, results_json, admissions_by_period, admissions_by_diagnosis = [], [], [], [], [], [], []
            
            age_min = "NA"
            age_max = "NA"
            
        else:
            
            # approximating to the nearest 10 
            total_patients = round(total_patients / 10) * 10
            # total_records = len(df_results)
            
            # Build aggregated results for frontend
            if not df_results.empty:
                # Ensure DiagCode is string
                df_results["DiagCode"] = df_results["DiagCode"].astype(str)

                # Gender counts
                gender_counts = (
                    df_results.groupby("Gender")["subject_key"]
                    .nunique()
                    .reset_index()
                    .rename(columns={"Gender": "gender", "subject_key": "count"})
                )
                
                gender_counts["count"] = gender_counts["count"].apply(anonymise_count)
                gender_counts = gender_counts.to_dict(orient="records")

                # Age groups (bucket by decades)
                today = pd.to_datetime("today")
                
                if settings.demo == "yes":

                    # Demo database contains Year_of_Birth only
                    df_results["Age"] = (
                        today.year - pd.to_numeric(
                            df_results["Year_of_Birth"],
                            errors="coerce"
                        )
                    )
                
                if settings.demo == "no":
                    # Production database contains full DOB
                    dob = pd.to_datetime(df_results["DOB"], errors="coerce")
                
                    df_results["Age"] = today.year - dob.dt.year - (
                        (dob.dt.month > today.month) |
                        ((dob.dt.month == today.month) & (dob.dt.day > today.day))
                    )

                
                bins = [0, 18, 30, 40, 50, 60, 70, 80, 90, 100, float("inf")]
                labels = ["0-17","18-29","30-39","40-49","50-59","60-69","70-79","80-89","90-99","100+"]
                
                df_results["AgeGroup"] = pd.cut(df_results["Age"], bins=bins, labels=labels, right=False)
                
                # Ensure all labels appear even if count is 0
                age_groups = (
                    df_results.groupby("AgeGroup", observed=True)["subject_key"]
                    .nunique()
                    .reindex(labels, fill_value=0)  # <-- reindex ensures missing groups appear with 0
                    .reset_index()
                    .rename(columns={"AgeGroup": "range", "subject_key": "count"})
                )
                
                age_groups["count"] = age_groups["count"].apply(anonymise_count)
                age_groups = age_groups.to_dict(orient="records")

                # Ethnicity counts
                ethnicity_counts = (
                    df_results.groupby("Ethnicity")["subject_key"]
                    .nunique()
                    .reset_index()
                    .rename(columns={"Ethnicity": "ethnicity", "subject_key": "count"})
                )
                
                ethnicity_counts["count"] = ethnicity_counts["count"].apply(anonymise_count)
                ethnicity_counts = ethnicity_counts.to_dict(orient="records")
                
                
                # -----------------------------
                # IMD 2025 distribution
                # -----------------------------
                
                # Define all IMD categories
                imd_labels = [str(i) for i in range(1, 11)] + ["Unknown"]
                
                # Convert IMD values to numeric
                imd_values = pd.to_numeric(
                    df_results["IMD_Decile"],
                    errors="coerce"
                )
                
                # Treat missing or invalid values as Unknown
                df_results["IMD_Category"] = (
                    imd_values
                    .where(imd_values.isin(range(1, 11)))
                    .astype("Int64")
                    .astype("string")
                    .fillna("Unknown")
                )
                
                # Count unique patients per IMD decile
                imd_counts = (
                    df_results.groupby("IMD_Category")["subject_key"]
                    .nunique()
                    .reindex(imd_labels, fill_value=0)
                    .reset_index()
                    .rename(columns={
                        "IMD_Category": "decile",
                        "subject_key": "count"
                    })
                )
                
                # Apply disclosure control
                imd_counts["count"] = (
                    imd_counts["count"].apply(anonymise_count)
                )
                
                # Convert to JSON-compatible format
                imd_counts = imd_counts.to_dict(orient="records")
                
                # Overall age range
                if df_results["Age"].notna().any():
                    age_min = int(df_results["Age"].min(skipna=True))
                    age_max = int(df_results["Age"].max(skipna=True))
                else:
                    age_min = "NA"
                    age_max = "NA"
                                    
                # Admissions by Month or Year
                
                df_results["Adm_Dt"] = pd.to_datetime(
                    df_results["Adm_Dt"], errors="coerce"
                )
                
                # Identify unique admissions
                unique_admissions = df_results.dropna(
                    subset=["Adm_Dt"]
                ).drop_duplicates(
                    subset=["subject_key", "Adm_Dt"]
                ).copy()
                    
                # # Calculate total unique hospital admissions (BEFORE disclosure control)
                # total_admissions = anonymise_count(len(unique_admissions))
                
                # print('Total admissions')
                # print(unique_admissions)
                
                # Determine the display date range
                # Use the admission dates selected by the user
                if start_date:
                    display_start = pd.to_datetime(start_date)
                else:
                    display_start = unique_admissions["Adm_Dt"].min()
                
                if end_date:
                    display_end = pd.to_datetime(end_date)
                else:
                    display_end = unique_admissions["Adm_Dt"].max()
                
                admissions_by_period = []
                
                if (
                    pd.notna(display_start)
                    and pd.notna(display_end)
                    and display_start <= display_end
                ):
                
                    # Determine the aggregation frequency
                    # More than 2 years: yearly
                    # 2 years or less: monthly
                    if (
                        display_end.normalize()
                        > display_start.normalize() + pd.DateOffset(years=2)
                    ):
                        admission_granularity = "yearly"
                        period_frequency = "Y"
                    else:
                        admission_granularity = "monthly"
                        period_frequency = "M"
                
                    # print(
                    #     f">>> ADMISSION GRANULARITY: "
                    #     f"{admission_granularity}"
                    # )
                
                    # Assign admissions to the corresponding period
                    unique_admissions["Admission_Period"] = (
                        unique_admissions["Adm_Dt"]
                        .dt.to_period(period_frequency)
                    )
                
                    # Aggregate admissions by month or year
                    admissions_by_period = (
                        unique_admissions
                        .groupby("Admission_Period")
                        .size()
                    )
                
                    # Generate all periods in the selected date range
                    all_periods = pd.period_range(
                        start=display_start,
                        end=display_end,
                        freq=period_frequency
                    )
                
                    # Add missing periods with zero admissions
                    admissions_by_period = (
                        admissions_by_period
                        .reindex(all_periods, fill_value=0)
                        .reset_index()
                    )
                
                    admissions_by_period.columns = ["period", "count"]
                
                    # Convert period to string for JSON
                    admissions_by_period["period"] = (admissions_by_period["period"].astype(str))
                    
                    # # Print actual counts before rounding
                    # print(f"\n>>> ADMISSIONS BEFORE ROUNDING ({admission_granularity.upper()})")
                    # print(admissions_by_period.to_string(index=False))
                    # print(f">>> TOTAL BEFORE ROUNDING: {admissions_by_period['count'].sum()}")
                
                    # Apply disclosure control after aggregation
                    admissions_by_period["count"] = (
                        admissions_by_period["count"]
                        .apply(anonymise_count)
                    )
                    
                    # Calculate total admissions AFTER disclosure control
                    total_admissions = int(admissions_by_period["count"].sum())
                    
                
                    # Convert results to a list of dictionaries
                    admissions_by_period = (
                        admissions_by_period.to_dict(orient="records")
                    )

                
                # --- Diagnoses included ---
                # Identify unique diagnosis occurrences
                df_results["DiagDt"] = pd.to_datetime(df_results["DiagDt"])

                # Ensure DiagCode is string
                df_results["DiagCode"] = df_results["DiagCode"].astype(str)
                
                unique_diagnoses = df_results.drop_duplicates(
                    subset=["subject_key", "DiagCode", "DiagDt"]
                )
                
                # # Calculate total recorded findings / disorders (BEFORE disclosure control )
                # total_findings = anonymise_count(len(unique_diagnoses))
                
                # Aggregate counts by code
                diagnoses_included = (
                    unique_diagnoses.groupby(["DiagCode"])
                    .size()
                    .reset_index(name="count")
                    .rename(columns={
                        "DiagCode": "code"
                    })
                )
                
                diagnoses_included["count"] = diagnoses_included["count"].apply(anonymise_count)
                diagnoses_included = diagnoses_included.to_dict(orient="records")
                
                # print(diagnoses_included)
                
                # Raw results
                results_json = df_results.to_dict(orient="records")
            else:
                total_patients = 0
                total_admissions = 0
                total_findings = 0
                gender_counts, age_groups, ethnicity_counts, imd_counts, results_json, admissions_by_period, admissions_by_diagnosis = [], [], [], [], [], [], []
                
                age_min = "NA"
                age_max = "NA"
        
        # # Build a set of diagnoses already included
        # if diagnoses_included:
        #     existing_diagnoses = {d["diagnosis"] for d in diagnoses_included}
            
       
        # Build mapping: DISPLAY -> CODE for must-have findings
        # Build mapping: CODE -> DISPLAY
        musthave_code_details = {}
        
        if cohort_definition.mustHaveFindings:
            for item in cohort_definition.mustHaveFindings:
                if item.codesWithDetails:
                    for detail in item.codesWithDetails:
                        if detail.code:
                            code = str(detail.code)
                            musthave_code_details[code] = {
                                "diagnosis": detail.display or code,
                                "codeType": detail.codeType or "Child code",
                                "timeFrame": {
                                    "start": detail.timeFrame.start if detail.timeFrame else (
                                        item.timeFrame.start if item.timeFrame else None
                                    ),
                                    "end": detail.timeFrame.end if detail.timeFrame else (
                                        item.timeFrame.end if item.timeFrame else None
                                    ),
                                },
                            }     
                            
        # print(musthave_code_display)
        
        # Build a new list in the correct order
        ordered_diagnoses = []
        
        for code, detail_info in musthave_code_details.items():
            existing_entry = next(
                (e for e in diagnoses_included if str(e["code"]) == code),
                None
            )
        
            if existing_entry:
                existing_entry["diagnosis"] = detail_info["diagnosis"]
                existing_entry["codeType"] = detail_info["codeType"]
                existing_entry["timeFrame"] = detail_info["timeFrame"]
                ordered_diagnoses.append(existing_entry)
            else:
                ordered_diagnoses.append({
                    "code": code,
                    "diagnosis": detail_info["diagnosis"],
                    "codeType": detail_info["codeType"],
                    "count": 0,
                    "timeFrame": detail_info["timeFrame"],
                })
                
        # Order diagnoses by count (highest first)
        diagnoses_included = sorted(
            ordered_diagnoses,
            key=lambda x: x["count"],
            reverse=True
        )
        
        # Calculate total recorded findings / disorders (AFTER disclosure control and filtering)
        total_findings = (
            int(sum(d["count"] for d in diagnoses_included))
            if musthaveSnomedCodes
            else None
        )
        
        # print(admissions_by_period)
        
        def build_timeframe_label(findings):
            if not findings:
                return None
        
            labels = []
        
            for item in findings:
                start = item.timeFrame.start if item.timeFrame else None
                end = item.timeFrame.end if item.timeFrame else None
        
                if start or end:
                    labels.append(f"Timeframe: {start or 'Any'} to {end or 'Any'}")
        
            return "; ".join(labels) if labels else None
        
        if settings.demo == 'yes':
            results_payload = {
                "title": cohort_definition.title,
                "total_patients": int(total_patients),
                "total_admissions": int(total_admissions),
                "total_findings": total_findings,
                "minAge": age_min,
                "maxAge": age_max,
                "genderCounts": gender_counts,
                "ageGroups": age_groups,
                "ethnicityCounts": ethnicity_counts,
                "imdCounts": imd_counts,
                "admissions_by_period": admissions_by_period,
                "admission_granularity": admission_granularity,
                "results": results_json,
                "diagnoses_included": build_timeframe_label(cohort_definition.mustHaveFindings),
                "diagnoses_excluded": build_timeframe_label(cohort_definition.mustNotHaveFindings),
                "selected_criteria": cohort_definition.model_dump(),
            }
            
            if musthaveSnomedCodes:
                results_payload["diagnoses_included"] = diagnoses_included
               

            if mustNOThaveSnomedCodes:
                results_payload["diagnoses_excluded"] = mustNOThaveDiagnosisDetails


            def sanitize_for_json(obj):
                """Recursively replace NaN/inf with None in dicts/lists."""
                if isinstance(obj, dict):
                    return {k: sanitize_for_json(v) for k, v in obj.items()}
                elif isinstance(obj, list):
                    return [sanitize_for_json(v) for v in obj]
                elif isinstance(obj, float):
                    if math.isnan(obj) or math.isinf(obj):
                        return None
                return obj

            # Apply to both payloads in one line
            results_payload = sanitize_for_json(results_payload) 
            
            return results_payload
        
        # print(settings.demo)
        if settings.demo == 'no':
            results_payload = {
                "title": cohort_definition.title,
                "email": cohort_definition.email,
                "total_patients": int(total_patients),
                "total_admissions": int(total_admissions),
                "total_findings": total_findings,
                "minAge": age_min,
                "maxAge": age_max,        
                "genderCounts": gender_counts,
                "ageGroups": age_groups,
                "ethnicityCounts": ethnicity_counts,
                "imdCounts": imd_counts,
                "admissions_by_period": admissions_by_period,
                "admission_granularity": admission_granularity,
                "results": results_json,
                "date_time_mail": datetime_mail,
                "selected_criteria": cohort_definition.model_dump(),
                }
        
            if musthaveSnomedCodes:
                results_payload["diagnoses_included"] = diagnoses_included
               
            
            if mustNOThaveSnomedCodes:
                results_payload["diagnoses_excluded"] = mustNOThaveDiagnosisDetails
            
            results_payload_4json = {
                "sql_query": final_query,
                "title": cohort_definition.title,
                "email": cohort_definition.email,
                "total_patients": int(total_patients),
                "total_admissions": int(total_admissions),
                "total_findings": total_findings,   
                "genderCounts": gender_counts,
                "ageGroups": age_groups,
                "ethnicityCounts": ethnicity_counts,
                "imdCounts": imd_counts,
                "admissions_by_period": admissions_by_period,
                "admission_granularity": admission_granularity,
                "diagnoses_included": diagnoses_included,
                "diagnoses_excluded": mustNOThaveDiagnosisDetails
                }
    
            def sanitize_for_json(obj):
                """Recursively replace NaN/inf with None in dicts/lists."""
                if isinstance(obj, dict):
                    return {k: sanitize_for_json(v) for k, v in obj.items()}
                elif isinstance(obj, list):
                    return [sanitize_for_json(v) for v in obj]
                elif isinstance(obj, float):
                    if math.isnan(obj) or math.isinf(obj):
                        return None
                return obj
            
            # Apply to both payloads in one line
            results_payload = sanitize_for_json(results_payload)
            results_payload_4json = sanitize_for_json(results_payload_4json)
            
            # Saving results
            filename_results = os.path.join(output_folder, f"{cohort_definition.title.replace(' ', '_')}_results_{datetime_title}.json")
    
            # Save definition as JSON
            with open(filename_results, "w") as f:
                json.dump(results_payload_4json, f, indent=4, allow_nan=True)
               
            
            # Saving HTML
            filename_results_html = os.path.join(output_folder, f"{cohort_definition.title.replace(' ', '_')}_results_html_{datetime_title}.html")
            generate_html_report(results_payload, filename_results_html)
            print("Saved results to results.json")
            
                
            # Generate HTML + PDF report
            # filename_pdf = os.path.join(output_folder, f"{cohort_definition.title.replace(' ', '_')}_{datetime_title}.pdf")
    
            # html_body, pdf_path = generate_report(results_payload, filename_pdf)
            # print("PDF generated at:", pdf_path)
    
            
            html_email_body = f"""
                <html>
                  <body style="font-family: Arial, sans-serif; line-height: 1.5;">
                    <p>Dear user,</p>
                
                    <p>
                      Please find attached the results of the request submitted to the
                      Patient Cohorting Tool on {datetime_mail}.
                    </p>
                    
                    <p>
                      To view the results, please double-click on the attached HTML file.
                      It should automatically open in your default web browser
                      (for example, Google Chrome, Microsoft Edge, or Mozilla Firefox).
                      <br /><br />
                      If the file does not open correctly, please download it to your
                      computer and then open it manually using a web browser.
                    </p>
                
                    <p>
                      If you have any issues, feedback, or comments, please email the
                      Barts Life Sciences data science team at 
                      <a href="mailto:bartshealth.bls.cohortingtool@nhs.net">
                        bartshealth.bls.cohortingtool@nhs.net.<br />
                      </a>
                    </p>
                    
                    <p>
                      <u>
                      Please do not respond to this email as it is unmonitored.
                      </u>
                    </p>
                
                    <p>
                      Kind regards,<br />
                      BLS data science team
                    </p>
                  </body>
                </html>
                """
        
            # Send results email
            try:
                send_results_email(
                    to_email=cohort_definition.email,
                    subject=f"Cohort Results: {cohort_definition.title}",
                    html_body=html_email_body,
                    # pdf_path=None, #pdf_path
                    sender_email=settings.sender_email,
                    smtp_server=settings.smtp_server,
                    smtp_port=settings.smtp_port,
                    app_password=settings.app_password,
                    output_folder = output_folder,
                    cohort_title = cohort_definition.title,
                    data_and_time = datetime_title,
                    html_attachment_path=Path(filename_results_html)        
                )
                print(f"Results email sent to {cohort_definition.email}")
                
                # # ==========================
                # # TEMPORARY EXCEPTION TEST
                # # ==========================
                # raise Exception("TEST: forced processing failure")
                
            except Exception as e1:
                
                error_trace = traceback.format_exc()
                
                html_email_body = f"""
                    <html>
                      <body style="font-family: Arial, sans-serif; line-height: 1.5;">
                        <p>Dear BLS cohorting tool team,</p>
                    
                        <p>
                          The patient cohorting request titled 
                          <b>{cohort_definition.title}</b> (submitted by <b>{cohort_definition.email}</b> on {datetime_title})
                          has <span style="color:red;"><b>failed</b></span> during processing.
                        </p>
                    
                        <p>
                          The error encountered was:
                          <br/>
                          <pre style="background:#f6f6f6; padding:10px; border-radius:5px; white-space:pre-wrap;">
                          {error_trace}
                          </pre>
                        </p>
                    
                        <p>
                          The cohort definition used for this request has been attached to this email
                          as a JSON file for debugging.
                        </p>
                    
                        <p>
                          Kind regards,<br/>
                          BLS Cohorting Tool Automated System
                        </p>
                      </body>
                    </html>
                    """
                    
                send_results_email(
                    to_email=settings.failure_email,
                    subject=f"Cohort Submission: {cohort_definition.title} - Failed Request 2",
                    html_body=html_email_body,
                    # pdf_path=None, #pdf_path
                    sender_email=settings.sender_email,
                    smtp_server=settings.smtp_server,
                    smtp_port=settings.smtp_port,
                    app_password=settings.app_password,
                    output_folder=output_folder,
                    cohort_title = cohort_definition.title,
                    data_and_time = datetime_title,
                    html_attachment_path=Path(filename)        
                )
                
                
                html_email_body_user = f"""
                    <html>
                      <body style="font-family: Arial, sans-serif; line-height: 1.5;">
                        <p>Dear user,</p>
                    
                        <p>
                          The patient cohorting request titled 
                          <b>{cohort_definition.title}</b> (submitted by <b>{cohort_definition.email}</b> on {datetime_title})
                          has <span style="color:red;"><b>failed</b></span> during processing.
                        </p>
                    
                        <p>
                          Please review the documentation of the tool before trying to submit another request.
                        </p>
                    
                        <p>
                          If you still have issues please email the
                          Barts Life Sciences data science team at 
                          <a href="mailto:bartshealth.bls.cohortingtool@nhs.net">
                            bartshealth.bls.cohortingtool@nhs.net.<br />
                          </a>
                        </p>
                        
                        <p>
                          <u>
                          Please do not respond to this email as it is unmonitored.
                          </u>
                        </p>
                    
                        <p>
                          Kind regards,<br />
                          BLS data science team
                        </p>
                      </body>
                    </html>
                    """
                
                send_results_email(
                    to_email=cohort_definition.email,
                    subject=f"Cohort Submission: {cohort_definition.title} - Failed Request 2",
                    html_body=html_email_body_user,
                    # pdf_path=None, #pdf_path
                    sender_email=settings.sender_email,
                    smtp_server=settings.smtp_server,
                    smtp_port=settings.smtp_port,
                    app_password=settings.app_password,
                    output_folder=output_folder,
                    cohort_title = cohort_definition.title,
                    data_and_time = datetime_title,
                    html_attachment_path=Path(filename)        
                )
             
                print(f"Failed to send email: {e1}")
    
            # Return JSON to frontend
            return results_payload
            pass

    except Exception as e2:
        try:
            
            error_trace = traceback.format_exc()
            
            # Identify SQL Server login timeout errors
            is_db_login_timeout = (
                isinstance(e2, pyodbc.OperationalError)
                and "HYT00" in str(e2)
                and "Login timeout expired" in str(e2)
            )
            
                       
            html_email_body = f"""
                <html>
                  <body style="font-family: Arial, sans-serif; line-height: 1.5;">
                    <p>Dear BLS cohorting tool team,</p>
                
                    <p>
                      The patient cohorting request titled 
                      <b>{cohort_definition.title}</b> (submitted by <b>{cohort_definition.email}</b> on {datetime_title})
                      has <span style="color:red;"><b>failed</b></span> during processing.
                    </p>
                
                    <p>
                      The error encountered was:
                      <br/>
                      <pre style="background:#f6f6f6; padding:10px; border-radius:5px; white-space:pre-wrap;">
                      {error_trace}
                      </pre>
                    </p>
                
                    <p>
                      The cohort definition used for this request has been attached to this email
                      as a JSON file for debugging.
                    </p>
                
                    <p>
                      Kind regards,<br/>
                      BLS Cohorting Tool Automated System
                    </p>
                  </body>
                </html>
                """
            
            # Select the message based on the error type
            if is_db_login_timeout:
                user_instructions = """
                    <p>
                      Unfortunately, we were unable to complete your request
                      due to a temporary technical issue.
                    </p>
            
                    <p>
                      Please try submitting your request again.
                    </p>
                """
            else:
                user_instructions = """
                    <p>
                      Please review the documentation of the tool before
                      trying to submit another request.
                    </p>
                """
                
            html_email_body_user = f"""
                <html>
                  <body style="font-family: Arial, sans-serif; line-height: 1.5;">
                    <p>Dear user,</p>
                
                    <p>
                      The patient cohorting request titled 
                      <b>{cohort_definition.title}</b> (submitted by <b>{cohort_definition.email}</b> on {datetime_title})
                      has <span style="color:red;"><b>failed</b></span> during processing.
                    </p>
                
                    {user_instructions}
                
                    <p>
                      If you still have issues please email the
                      Barts Life Sciences data science team at 
                      <a href="mailto:bartshealth.bls.cohortingtool@nhs.net">
                        bartshealth.bls.cohortingtool@nhs.net.<br />
                      </a>
                    </p>
                    
                    <p>
                      <u>
                      Please do not respond to this email as it is unmonitored.
                      </u>
                    </p>
                
                    <p>
                      Kind regards,<br />
                      BLS data science team
                    </p>
                  </body>
                </html>
                """
            
            if settings.demo == 'yes':
                send_results_email(
                    to_email=settings.failure_email,
                    subject=f"Cohort Submission: {cohort_definition.title} - Failed Request 1",
                    html_body=html_email_body,
                    # pdf_path=None, #pdf_path
                    smtp_server=settings.smtp_server,
                    smtp_port=settings.smtp_port,
                    app_password=settings.app_password,
                    output_folder=output_folder,
                    cohort_title = cohort_definition.title,
                    data_and_time = datetime_title,
                    html_attachment_path=Path(filename) 
                    )
            
            if settings.demo == 'no':
                send_results_email(
                    to_email=settings.failure_email,
                    subject=f"Cohort Submission: {cohort_definition.title} - Failed Request 1",
                    html_body=html_email_body,
                    # pdf_path=None, #pdf_path
                    sender_email=settings.sender_email,
                    smtp_server=settings.smtp_server,
                    smtp_port=settings.smtp_port,
                    app_password=settings.app_password,
                    output_folder=output_folder,
                    cohort_title = cohort_definition.title,
                    data_and_time = datetime_title,
                    html_attachment_path=Path(filename)        
                    )
                
                send_results_email(
                    to_email=cohort_definition.email,
                    subject=f"Cohort Submission: {cohort_definition.title} - Failed Request 1",
                    html_body=html_email_body_user,
                    # pdf_path=None, #pdf_path
                    sender_email=settings.sender_email,
                    smtp_server=settings.smtp_server,
                    smtp_port=settings.smtp_port,
                    app_password=settings.app_password,
                    output_folder=output_folder,
                    cohort_title = cohort_definition.title,
                    data_and_time = datetime_title,
                    html_attachment_path=Path(filename)        
                )
            
            print("Email with errors sent")
         
          
        except Exception as e3:
            print(f"Failed to send email: {e3}")



@router.post("/cohort/select")
async def run_select(cohort_definition: CohortDefinition):

    if settings.demo == "yes":
        return process_cohort(cohort_definition)

    else:
        get_queue().put(cohort_definition.model_dump())

        return {
            "status": "processing",
            "message": (
                "Your request is being processed in the background. "
                "You will receive an email when results are ready."
            ),
        }
    

    
