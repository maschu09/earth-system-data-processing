# Hourly Precipitation Analysis in NRW

An interactive **Streamlit** application for exploring and analysing historical hourly precipitation data in **North Rhine-Westphalia (NRW), Germany**, based on open datasets provided by the **German Weather Service (DWD)**.

This project was developed as the **final project** for the *Earth System Data Processing (ESDP)* course at the University of Cologne. It extends earlier work on automated access to DWD hourly precipitation data conducted in Homework 1 of the course.

## Project Motivation

Precipitation is a key climate variable with significant environmental and socio-economic implications. Intense rainfall events are closely linked to flood risk, infrastructure stress, and extreme weather impacts. Understanding spatial and temporal precipitation patterns is therefore important for:

- Climate and environmental research  
- Regional risk assessment  
- Infrastructure planning  
- Hydrological and flood analysis  
- Data-driven climate services  

This application focuses on hourly station observations, enabling detailed analysis of short-term precipitation variability and extreme events.

## Open Data Context

All data used in this project are fully **open-access** and publicly available via the DWD Climate Data Center (CDC):

https://opendata.dwd.de/climate_environment/CDC/observations_germany/climate/hourly/precipitation/

No authentication, API key, or registration is required.  
Data are distributed via a transparent and well-structured directory system, which makes them particularly suitable for automated data pipelines and reproducible workflows.

The use of open data ensures that the entire analysis can be independently reproduced by any user with internet access.

## Application Overview

This application analyses quality-controlled historical hourly precipitation observations from the German Weather Service (DWD) Climate Data Center (CDC).

The analysis is based on the official historical archive (1995–2024) and supports both:

- Region-wide exploration across North Rhine-Westphalia (NRW)
- Detailed single-station analysis

For a selected time period, the application computes:

- Maximum hourly precipitation (mm/h)  
- Total precipitation (mm)  
- Wet-hour count (R1 > 0) and relative share (%)  
- Intensity statistics for wet hours (mean and selected percentiles)  
- Annual climate summary  
- Monthly climate profile  
- Extreme events based on a station-specific P95 wet-hour intensity threshold  

Optional filtering by precipitation type (WRTR) can be applied after data loading.

All results can be exported in CSV format.

## Data Source

Dataset: *Hourly station observations of precipitation for Germany*  
Version: v24.03  
Provider: DWD Climate Data Center (CDC)  
Licence: Creative Commons CC BY 4.0  

The dataset originates from stations operated by the Deutscher Wetterdienst (DWD) and legally as well as qualitatively equivalent partner networks. It includes extensive station metadata such as station relocations, instrument changes, algorithm changes, and quality flags.

The dataset is divided into two directories:

- `historical/` – versioned archive with completed quality control  
- `recent/` – daily updated data with quality control not yet finalised  

For this project, only the **historical archive** was used.  
The historical directory contains data that have undergone extended and completed quality control procedures. During annual version updates, corrections and historical additions are incorporated, but within each version the values remain constant.

Using the historical archive ensures data stability, reproducibility, and methodological consistency.

### Dataset Characteristics

The dataset used in this project has the following main properties:

- **Temporal resolution:** hourly observations  
- **Statistical measure:** hourly precipitation sums  
- **Unit:** millimetres (mm)  
- **Temporal coverage in the historical archive:**  
  01 September 1995 – 31 December 2024  
- **Spatial coverage:** meteorological stations distributed across Germany  

The application uses the full available historical period (1995–2024) for all selected stations.

After filtering for stations located in **North Rhine-Westphalia (NRW)** and verifying temporal data availability,  
the final dataset comprises **101 precipitation stations**.

## Spatial Scope

Although the DWD hourly precipitation dataset covers all German federal states, the present analysis focuses exclusively on **North Rhine-Westphalia (NRW)**.

This restriction serves both methodological and computational purposes. Processing the complete national archive would require handling more than one thousand station files, resulting in significantly increased storage demands and processing time.

NRW was selected as a representative regional case study due to its dense station network and its climatic heterogeneity within a geographically confined area. Limiting the analysis to a single federal state allows structured regional investigation while ensuring computational efficiency.

## Choice of Implementation Platform

The application was implemented using **Streamlit**, a Python-based framework for interactive data applications.

Streamlit was selected for the following reasons:

- Seamless integration with the Python scientific stack (pandas, requests, pyarrow, folium)  
- Rapid development of interactive user interfaces  
- Clear separation between data processing logic and visualisation  
- Suitability for reproducible, script-based workflows  

Using Streamlit allows transforming a data-processing pipeline into an accessible interactive tool without requiring complex web development frameworks.


## Data Pipeline Overview

The application follows a structured data workflow:

### 1. Archive Discovery  
The DWD historical directory is parsed to identify available station ZIP archives.

### 2. Archive Selection  
Relevant archives are selected based on:
- Spatial selection (NRW stations)
- Time range overlap

### 3. Download  
ZIP files are downloaded if not already cached locally.

### 4. Parsing  
Hourly precipitation time series are extracted from the station archives and parsed into pandas DataFrames.

### 5. Parquet Caching  
Parsed data are stored in **Parquet format** for efficient reuse and faster repeated analysis.

### 6. In-memory Filtering
After initial download and caching in Parquet format, additional filtering
(e.g., sub-period selection and WRTR precipitation type filtering)
is performed directly on the locally stored dataset without re-downloading data.

### 7. Analysis

The analytical component computes:
- Maximum hourly precipitation intensity (mm/h)  
- Total precipitation sums (mm)  
- Wet-hour count (R1 > 0) and relative frequency (%)  
- Intensity statistics for wet hours (mean and selected percentiles)  
- Station-specific extreme events based on a P95 wet-hour intensity threshold  

### 8. Visualisation

Results are presented through:
- Interactive station and regional maps (Folium)  
- Ranked tables and statistical summaries  
- Downloadable CSV exports for further analysis  

## Extreme Event Definition

Extreme precipitation events are identified using a percentile-based approach:

- Wet hours are defined as hours with precipitation > 0 mm  
- The 95th percentile (P95) of wet-hour intensity is computed per station  
- Hours exceeding this threshold are classified as extreme  

This ensures station-specific normalisation and comparability across different climatic conditions.


## Project Structure

The repository is organised as follows:

- **app.py** – Streamlit application and user interface  
- **core.py** – Data access, parsing, and analytical workflow  
- **requirements.txt** – Python dependencies  
- **data/** – Raw downloaded archives and Parquet cache (git-ignored) 
- **outputs/** – Auto-generated maps, tables and CSV exports
- **README.md** – Project documentation  


## Installation

Clone the repository:

```bash
git clone <repository-url>
cd <repository-name>
```
Create and activate a virtual environment:

Windows (PowerShell):
```bash
python -m venv venv
venv\Scripts\activate
```
macOS / Linux:
```bash
python3 -m venv venv
source venv/bin/activate
```

Install dependencies:

```bash
pip install -r requirements.txt
```

Run the application:
```bash
streamlit run app.py
```

## Notes on Reproducibility and Performance

- Large raw data files and cached outputs are excluded via `.gitignore`
- The workflow separates download and analysis to avoid redundant data transfers
- Parquet caching significantly improves performance for repeated analysis
- The project is designed for reproducible open-data workflows

## Academic Context

This project was developed as the **final project** for the  *Earth System Data Processing (ESDP)* course at the University of Cologne.

Instructor: Prof. Dr. Martin Schultz  


## Author

**Darya Fomicheva**  
Master’s Program in Computer Science  
University of Cologne 