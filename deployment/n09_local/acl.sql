-- Accepted S00 and S01 grants, role substitution only.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO veqta_n09_runtime;
GRANT SELECT, INSERT, UPDATE ON accounts_user TO veqta_n09_runtime;
GRANT SELECT, INSERT, DELETE ON accounts_user_groups, accounts_user_user_permissions, auth_group_permissions TO veqta_n09_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON auth_group, django_session TO veqta_n09_runtime;
GRANT SELECT ON auth_permission, django_content_type TO veqta_n09_runtime;
GRANT SELECT, INSERT ON django_admin_log TO veqta_n09_runtime;
GRANT USAGE ON SEQUENCE accounts_user_id_seq, accounts_user_groups_id_seq, accounts_user_user_permissions_id_seq,
    auth_group_id_seq, auth_group_permissions_id_seq, django_admin_log_id_seq TO veqta_n09_runtime;
-- Only the isolated runtime role. The schema owner provisions these grants.
GRANT SELECT ON direction, operation_kind, document_kind, organization, site, work, document,
  request, reminder, work_organization, work_site, document_organization, document_site,
  work_identifier, document_identifier, work_document, history_fact, history_document,
  history_reference, command_attempt TO veqta_n09_runtime;
GRANT INSERT(label,is_active,code), UPDATE(label,is_active) ON direction,operation_kind,document_kind TO veqta_n09_runtime;
GRANT INSERT(label,is_active), UPDATE(label,is_active) ON organization,site TO veqta_n09_runtime;
GRANT INSERT(direction_id,operation_kind_id,assignee_id,period_start,period_end,context_note,description,state,due_date,priority),
  UPDATE(direction_id,operation_kind_id,assignee_id,period_start,period_end,context_note,description,state,due_date,priority) ON work TO veqta_n09_runtime;
GRANT INSERT(direction_id,document_kind_id,period_start,period_end,context_note,number,document_date,original_name,size_bytes,sha256,relative_path),
  UPDATE(direction_id,document_kind_id,period_start,period_end,context_note,number,document_date) ON document TO veqta_n09_runtime;
GRANT INSERT(work_id,subject,recipient,due_date,state), UPDATE(subject,recipient,due_date,state) ON request TO veqta_n09_runtime;
GRANT INSERT(work_id,request_id,action_note,attention_at,state), UPDATE(action_note,attention_at,state) ON reminder TO veqta_n09_runtime;
GRANT INSERT(work_id,organization_id), DELETE ON work_organization TO veqta_n09_runtime;
GRANT INSERT(work_id,site_id), DELETE ON work_site TO veqta_n09_runtime;
GRANT INSERT(document_id,organization_id), DELETE ON document_organization TO veqta_n09_runtime;
GRANT INSERT(document_id,site_id), DELETE ON document_site TO veqta_n09_runtime;
GRANT INSERT(work_id,raw_value,kind), DELETE ON work_identifier TO veqta_n09_runtime;
GRANT INSERT(document_id,raw_value,kind), DELETE ON document_identifier TO veqta_n09_runtime;
GRANT INSERT(work_id,document_id,purpose), DELETE ON work_document TO veqta_n09_runtime;
GRANT INSERT(kind,work_id,document_id,request_id,reminder_id,direction_id,operation_kind_id,document_kind_id,organization_id,site_id,actor_id,actor_label,recorded_at,payload) ON history_fact TO veqta_n09_runtime;
GRANT INSERT(fact_id,document_id,slot,snapshot) ON history_document TO veqta_n09_runtime;
GRANT INSERT(fact_id,target_fact_id,role) ON history_reference TO veqta_n09_runtime;
GRANT INSERT(token,actor_id,operation,intent_digest,scope,status,result,created_at,work_id,relative_path,size_bytes,sha256,stage_key,stage_identity),
 UPDATE(status,result,stage_key,stage_identity) ON command_attempt TO veqta_n09_runtime;
GRANT USAGE ON SEQUENCE direction_id_seq, operation_kind_id_seq, document_kind_id_seq,
 organization_id_seq, site_id_seq, work_id_seq, document_id_seq, request_id_seq, reminder_id_seq,
 work_organization_id_seq, work_site_id_seq, document_organization_id_seq, document_site_id_seq,
 work_identifier_id_seq, document_identifier_id_seq, work_document_id_seq, history_fact_id_seq,
 history_document_id_seq, history_reference_id_seq TO veqta_n09_runtime;
