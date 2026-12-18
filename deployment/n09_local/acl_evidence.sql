\pset pager off
SELECT current_database(), current_user, current_setting('port');
SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolinherit
FROM pg_roles WHERE rolname IN ('veqta_n09_runtime','veqta_n09_migrator') ORDER BY 1;
SELECT g.rolname AS granted, m.rolname AS member, admin_option
FROM pg_auth_members a JOIN pg_roles g ON g.oid=a.roleid JOIN pg_roles m ON m.oid=a.member
WHERE g.rolname LIKE 'veqta_n09_%' OR m.rolname LIKE 'veqta_n09_%';
SELECT datname, datdba::regrole AS owner, datacl FROM pg_database ORDER BY 1;
SELECT nspname, nspowner::regrole AS owner, nspacl FROM pg_namespace WHERE nspname='public';
SELECT relname, relkind, relowner::regrole AS owner, relacl FROM pg_class
WHERE relnamespace='public'::regnamespace AND relkind IN ('r','p','S','v','m','f') ORDER BY 1;
SELECT c.relname, a.attname, a.attacl FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
WHERE c.relnamespace='public'::regnamespace AND a.attnum>0 AND NOT a.attisdropped AND a.attacl IS NOT NULL ORDER BY 1,2;
SELECT proname, proowner::regrole AS owner, proacl FROM pg_proc WHERE pronamespace='public'::regnamespace ORDER BY 1;
SELECT defaclrole::regrole AS owner, defaclnamespace, defaclobjtype, defaclacl FROM pg_default_acl ORDER BY 1,2,3;
DO $$
BEGIN
 IF EXISTS (SELECT FROM pg_class WHERE relnamespace='public'::regnamespace AND relkind IN ('r','p','S','v','m','f')
            AND relowner <> 'veqta_n09_migrator'::regrole)
 OR EXISTS (SELECT FROM pg_auth_members WHERE roleid IN ('veqta_n09_migrator'::regrole,'veqta_n09_runtime'::regrole)
                                      OR member IN ('veqta_n09_migrator'::regrole,'veqta_n09_runtime'::regrole))
 OR EXISTS (SELECT FROM pg_database d, LATERAL aclexplode(COALESCE(datacl,acldefault('d',datdba))) a
            WHERE datname='veqta_dev_n09' AND a.grantee=0)
 OR EXISTS (SELECT FROM pg_namespace n, LATERAL aclexplode(COALESCE(nspacl,acldefault('n',nspowner))) a
            WHERE nspname='public' AND a.grantee=0)
 OR EXISTS (SELECT FROM pg_class c, LATERAL aclexplode(COALESCE(relacl,acldefault(CASE WHEN relkind='S' THEN 's' ELSE 'r' END::"char",relowner))) a
            WHERE relnamespace='public'::regnamespace AND relkind IN ('r','p','S','v','m','f') AND a.grantee=0)
 OR has_schema_privilege('veqta_n09_runtime','public','CREATE')
 OR has_database_privilege('veqta_n09_runtime','veqta_dev_n09','TEMP')
 OR has_database_privilege('veqta_n09_runtime','veqta_dev_n09','CREATE')
 OR EXISTS (SELECT FROM pg_roles WHERE rolname IN ('veqta_n09_migrator','veqta_n09_runtime')
            AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls OR rolinherit))
 THEN RAISE EXCEPTION 'N09 ACL boundary violation';
 END IF;
END $$;
