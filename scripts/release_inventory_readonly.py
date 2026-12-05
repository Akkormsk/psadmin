import os,json,hashlib
from pathlib import Path
from django.apps import apps
from django.db import connection,transaction
from django.db.models import Sum,Count
from django.db.migrations.recorder import MigrationRecorder
from django.conf import settings

def digest(v): return hashlib.sha256(json.dumps(v,sort_keys=True,default=str).encode()).hexdigest()
with transaction.atomic():
 with connection.cursor() as cursor:
  cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
  cursor.execute('SELECT transaction_timestamp()')
  captured_at=str(cursor.fetchone()[0])
 tables=set(connection.introspection.table_names())
 output={'captured_at':captured_at,'database_vendor':connection.vendor,'migrations':list(MigrationRecorder.Migration.objects.order_by('app','name').values_list('app','name')),'models':{},'flags':{},'versions':{}}
 for model in apps.get_models():
  if not model._meta.managed or model._meta.proxy or model._meta.db_table not in tables:continue
  label=model._meta.label
  row={'table':model._meta.db_table,'count':model.objects.count(),'fields':[f.name for f in model._meta.concrete_fields]}
  money=[f for f in model._meta.concrete_fields if f.get_internal_type()=='DecimalField']
  if model._meta.app_label in {'calculator','finance','cash','payroll'} or model._meta.model_name in {'order','orderestimate','orderline','tenderestimate','tenderline'}:
   row['row_fingerprints']={str(r['id']):digest(r) for r in model.objects.order_by('pk').values().iterator()}
  if money:
   row['money_fingerprints']={f.name:digest(model.objects.aggregate(total=Sum(f.name))) for f in money}
  relations={}
  for f in model._meta.concrete_fields:
   if not f.is_relation or not getattr(f,'many_to_one',False):continue
   relations[f.name]={'null':model.objects.filter(**{f.name+'__isnull':True}).count()}
  if relations:row['relations']=relations
  if model._meta.model_name in {'tenderestimate','orderestimate','tenderline','orderline','estimate','tender','order','tendercomputejob','pullrun','eisintakerun','intakesourcerun'}:
   for f in model._meta.concrete_fields:
    if f.name in {'status','source','outcome_status'}:
     row[f.name+'_counts']=list(model.objects.values(f.name).annotate(count=Count('pk')).order_by(f.name))
  if model._meta.model_name=='eisintakesettings':
   cfg=model.objects.values('enabled','controller').first()
   row['controller_state']={'enabled':cfg['enabled'],'activation_verified':cfg['controller'].get('activation_verified'),'authorized_sources':cfg['controller'].get('authorized_sources')} if cfg else None
  output['models'][label]=row
 for key in ['MODULBANK_AUTOSYNC_ENABLED','OASIS_AUTOSYNC_ENABLED','EIS_NETPROBE_ON_START','TENDER_AUTOPULL_ENABLED','TENDER_AUTOPULL_WEB_ENABLED','EAT_PULL_ENABLED','EIS_DIRECT_INTAKE','GOSPLAN_API_DISABLED','TENDER_DISCOVERY_ROLE','CALCULATION_V2_AUTO_INTAKE_ENABLED','CALCULATION_V2_SOURCE_MEMORY_ENABLED']:
  output['flags'][key]={'env':os.environ.get(key),'setting':getattr(settings,key,None)}
 for filename in ['/app/.twin-version','/app/.release-sha']:
  p=Path(filename)
  if p.is_file(): output['versions'][filename]=p.read_text().strip()
 print(json.dumps(output,ensure_ascii=False,default=str))
