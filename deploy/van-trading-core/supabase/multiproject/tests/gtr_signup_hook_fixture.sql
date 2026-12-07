CREATE FUNCTION public.hook_before_user_created(event jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
declare
  v_provider text;
  v_via text;
begin
  v_provider := lower(coalesce(event->'user'->'app_metadata'->>'provider', ''));
  v_via := coalesce(event->'user'->'app_metadata'->>'gtr_provisioned_via', '');

  if v_provider in ('google', 'apple') then
    return '{}'::jsonb;
  end if;

  -- Canonical path is supabase_auth_edge. auth_otp remains accepted only for
  -- backward compatibility with accounts provisioned before the cutover.
  if v_via in ('supabase_auth_edge', 'auth_otp', 'hr_onboarding') then
    return '{}'::jsonb;
  end if;

  return jsonb_build_object(
    'error',
    jsonb_build_object(
      'message',
      'Public signup is disabled. Use the Nissan GTR Auto Supabase Auth flow or Google/Apple sign-in.',
      'http_code',
      403
    )
  );
end;
$$;
