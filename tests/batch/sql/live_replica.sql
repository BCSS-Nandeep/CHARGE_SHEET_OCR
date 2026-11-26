-- STRUCTURE ONLY (no data) of the live IR-54 tables and dopams_uploads, as read from dopams_cctns_v2 on 2026-11-26.
-- Used to test the schema update and the loader on a throwaway local PostgreSQL. Never run this on a real database.
CREATE SCHEMA IF NOT EXISTS ir_db;
CREATE SCHEMA IF NOT EXISTS dopams_app;

CREATE TABLE ir_db.ir_54_data (
  "IR_of_Accused" varchar, "District_Commissionerate" varchar, "Police_Station" varchar, "Cr_No" varchar, "Section_of_Law" varchar,
  "Name_of_Accused" varchar, "Father_Name" varchar, "DOB_Age" varchar, "Present_Address" text, "Native_Address" text,
  "Native_State" varchar, "Mobile_No" varchar, "PAN_No" varchar, "Aadhar_No" varchar, "Ration_Card_No" varchar,
  "Vehicle_RC_No" varchar, occupation varchar, identification_marks varchar, "DL_No" varchar, "Bank_Acount_Details" text,
  "Bank_Statement_Obtained_or_Not" varchar, "CDR_obtained_or_not" varchar, "Update_Database_cdat" varchar,
  "Update_Database_DOPAMS" varchar, "Nationality" varchar, "Accused_Status_Arrested_Absconding" varchar, "Offender_Type" varchar,
  "Mode_of_Financial_Transactions" varchar, "Mode_of_Drug_Procurement" varchar, "Mode_of_Drug_Delivery" varchar,
  "Preventive_Action" varchar, "Fit_for_68_F" varchar, "Fit_for_PITNDPS_Act" varchar, "History_Sheet_details" text,
  "Whether_booked_or_Counselled_or_not" varchar, "Remarks" text,
  created_by varchar, created_at timestamp, updated_by varchar, updated_at timestamp);

CREATE TABLE ir_db."Ir_54_PreviousCases" (
  "IR_of_Accused" varchar, "District_Commissionerate" varchar, "Police_Station" varchar, "Cr_No" varchar, "Section_of_Law" varchar,
  "Name_of_Accused" varchar, "Father_Name" varchar, "Previous_Cr_No" varchar, "Previous_Section_of_Law" varchar,
  previous_police_station varchar, "Previous_District_Commissionerate" varchar, "Previous_case_state" varchar,
  created_by varchar, created_at timestamp, updated_by varchar, updated_at timestamp);

CREATE TABLE ir_db."Ir_54_passport" (
  "IR_of_Accused" varchar, "District_Commissionerate" varchar, "Police_Station" varchar, "Cr_No" varchar, "Section_of_Law" varchar,
  "Name_of_Accused" varchar, "Father_Name" varchar, "Passport_No" varchar, "Passport_Place_of_Issue" varchar,
  "Passport_Date_of_Issue" date, "Date_of_Passport_Expiry" date, "Passport_issued_Country" varchar,
  created_by varchar, created_at timestamp, updated_by varchar, updated_at timestamp);

CREATE TABLE ir_db."Ir_54_socialmedia" (
  "IR_of_Accused" varchar, "District_Commissionerate" varchar, "Police_Station" varchar, "Cr_No" varchar, "Section_of_Law" varchar,
  "Name_of_Accused" varchar, "Father_Name" varchar, "Social_Media_Accounts" varchar, "Social_Media_Links" text,
  created_by varchar, created_at timestamp, updated_by varchar, updated_at timestamp);

CREATE TABLE ir_db."Ir_54_uploaded_documents" (
  "IR_of_Accused" varchar, "District_Commissionerate" varchar, "Police_Station" varchar, "Cr_No" varchar, "Section_of_Law" varchar,
  "Name_of_Accused" varchar, "Father_Name" varchar, "FIR" text, photograph text, "Interrogation_report" text,
  "Confession_statement" text, bank_statement text, "CDAT_Links" text, "DOPAMS_Links" text, "Mobile_Analisys_Data" text,
  file_path text, created_by varchar, created_at timestamp, updated_by varchar, updated_at timestamp);

CREATE TABLE dopams_app.dopams_uploads (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(), entity_type varchar NOT NULL, entity_id varchar NOT NULL, doc_kind varchar NOT NULL,
  file_name varchar, file_path varchar, file_url varchar, mime_type varchar, size_bytes bigint, uploaded_by uuid,
  is_deleted boolean NOT NULL DEFAULT false, created_at timestamp NOT NULL DEFAULT now(), updated_at timestamp NOT NULL DEFAULT now());
