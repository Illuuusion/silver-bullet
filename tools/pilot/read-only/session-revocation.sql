-- Deployment security objects for a NEW disposable read-only copy, not an app
-- schema migration. Application tables/revision stay at 0061. Installer substitutes
-- exactly one validated owner UUID. Run in a transaction as the copy administrator.
CREATE ROLE sb_session_revoker NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
    NOINHERIT NOREPLICATION NOBYPASSRLS;
CREATE SCHEMA sb_session_control AUTHORIZATION sb_session_revoker;
REVOKE ALL ON SCHEMA sb_session_control FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO sb_session_revoker;
GRANT SELECT ON public.users, public.creators, public.user_sessions, public.pilot_access
    TO sb_session_revoker;
-- Required only for the common issuance/revocation row lock. Not inherited by API.
GRANT UPDATE (id) ON public.users TO sb_session_revoker;
GRANT UPDATE (revoked_at) ON public.user_sessions TO sb_session_revoker;

CREATE FUNCTION sb_session_control.revoke(secret text, csrf text, all_sessions boolean)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    owner_id uuid := '__OWNER_UUID__'::uuid;
    session_id uuid;
    secret_hash text;
    csrf_hash text;
    moment timestamptz;
BEGIN
    -- The post-lock statement must see issuance committed while this call waited.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Session revocation unavailable';
    END IF;
    IF secret IS NULL OR secret !~ '^[A-Za-z0-9_-]{43}$'
       OR csrf IS NULL OR csrf !~ '^[0-9a-f]{64}$' OR all_sessions IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Session revocation unavailable';
    END IF;
    secret_hash := encode(sha256(convert_to('superapp:session:v1', 'UTF8') ||
                                '\x00'::bytea || convert_to(secret, 'UTF8')), 'hex');
    csrf_hash := encode(sha256(convert_to('superapp:csrf:v1', 'UTF8') ||
                              '\x00'::bytea || convert_to(csrf, 'UTF8')), 'hex');
    -- Reject unproven requests before taking any owner lock.
    SELECT s.id INTO session_id FROM public.user_sessions s
    WHERE s.user_id = owner_id AND s.secret_digest = secret_hash
      AND s.csrf_secret_digest = csrf_hash AND s.revoked_at IS NULL
      AND s.authenticated_at <= clock_timestamp() AND s.expires_at > clock_timestamp();
    IF session_id IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Session revocation unavailable';
    END IF;
    -- Identical lock to IdentityService.issue_session and normal logout-all.
    -- Also orders revocation against user disable/delete and identity operations
    -- that take the User row lock. No replacement advisory lock/race is introduced.
    PERFORM u.id FROM public.users u WHERE u.id = owner_id FOR UPDATE;
    moment := clock_timestamp();
    -- READ COMMITTED takes a fresh snapshot after a waiting lock. Revalidate proof,
    -- status, ownership and admission before touching any session.
    IF NOT EXISTS (
        SELECT 1 FROM public.user_sessions s
        JOIN public.users u ON u.id = s.user_id
        JOIN public.creators c ON c.owner_user_id = u.id
        JOIN public.pilot_access p ON p.user_id = u.id
        WHERE s.id = session_id AND s.user_id = owner_id
          AND s.secret_digest = secret_hash AND s.csrf_secret_digest = csrf_hash
          AND s.revoked_at IS NULL AND s.authenticated_at <= moment AND s.expires_at > moment
          AND u.status = 'active' AND p.redeemed_at IS NOT NULL AND p.revoked_at IS NULL
    ) THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Session revocation unavailable';
    END IF;
    UPDATE public.user_sessions s SET revoked_at = moment
    WHERE s.user_id = owner_id AND s.revoked_at IS NULL
      AND (all_sessions OR s.id = session_id);
END
$function$;
ALTER FUNCTION sb_session_control.revoke(text, text, boolean) OWNER TO sb_session_revoker;
REVOKE ALL ON FUNCTION sb_session_control.revoke(text, text, boolean) FROM PUBLIC;
GRANT USAGE ON SCHEMA sb_session_control TO sb_view_copy;
GRANT EXECUTE ON FUNCTION sb_session_control.revoke(text, text, boolean) TO sb_view_copy;
REVOKE UPDATE (revoked_at) ON public.user_sessions FROM sb_view_copy;
