import datetime as dt
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
import sidebar_data
from sidebar_data import compact_tokens,parse_usage,item_usage,known_total


class UsageTests(unittest.TestCase):
    def test_realtime_mode_default_and_strict_boolean(self):
        from sidebar_data import validate_config
        base={'version':1,'items':[{'id':'weekly','type':'weekly_quota','label':'周额度'}]}
        import copy
        self.assertTrue(validate_config(copy.deepcopy(base))['realtimeMetricsEnabled'])
        for mode in (True,False):
            self.assertIs(validate_config(dict(copy.deepcopy(base),realtimeMetricsEnabled=mode))['realtimeMetricsEnabled'],mode)
        for invalid in (0,1,'true','false',None,[],{}):
            with self.subTest(invalid=invalid),self.assertRaises(ValueError):
                validate_config(dict(copy.deepcopy(base),realtimeMetricsEnabled=invalid))

    def test_realtime_mode_roundtrip_isolated_from_live_config(self):
        import tempfile
        from sidebar_data import load_config,save_config
        with tempfile.TemporaryDirectory() as directory,patch('sidebar_data.CONFIG',Path(directory)/'config.json'):
            for mode in (True,False):
                save_config({'version':1,'items':[{'id':'weekly','type':'weekly_quota','label':'周额度'}],
                             'realtimeMetricsEnabled':mode})
                self.assertIs(load_config()['realtimeMetricsEnabled'],mode)

    def test_integer_units_and_promotion(self):
        for raw,expected in [(None,'—'),(0,'0'),(999,'999'),(1000,'1K'),(123456789,'123M'),(999500,'1M'),(999500000,'1B')]:
            self.assertEqual(compact_tokens(raw),expected)

    def test_cache_not_double_counted(self):
        now=dt.datetime.now().astimezone()
        report={'range':'today','generatedAt':now.timestamp()*1000,'providers':[
            {'provider':'SKG','totalTokens':110,'inputTokens':100,'outputTokens':10,'cachedInputTokens':80,'requests':3,'reportedRequests':2}]}
        data=parse_usage(report)
        self.assertEqual(item_usage(data,'SKG',now)['totalTokens'],110)
        self.assertEqual(item_usage(data,'openai',now)['totalTokens'],0)
        self.assertIsNone(item_usage(data,'SKG',now+dt.timedelta(days=1)))
        self.assertIsNone(item_usage(data,'SKG',now+dt.timedelta(seconds=181)))
        data['partial']=True
        self.assertIsNone(item_usage(data,'openai',now))
        data['providers']['SKG']['reportedRequests']=0
        self.assertIsNone(item_usage(data,'SKG',now))

    def test_30day_range_and_missing_reports(self):
        now=dt.datetime.now().astimezone()
        report={'range':'30d','generatedAt':now.timestamp()*1000,'providers':[{'provider':'openai','totalTokens':321,'requests':5,'reportedRequests':4}]}
        with self.assertRaises(ValueError):parse_usage(report)
        data=parse_usage(report,'30d')
        self.assertEqual(data['range'],'30d')
        self.assertEqual(item_usage(data,'openai',now,max_age=900)['totalTokens'],321)
        self.assertEqual(item_usage(data,'openai',now,max_age=900)['reportedRequests'],4)
        self.assertIsNone(item_usage(data,'openai',now+dt.timedelta(seconds=901),max_age=900))

    def test_bad_response_rejected(self):
        with self.assertRaises(ValueError):parse_usage({'range':'all','providers':[]})

    def test_missing_counts_unreported_requests_and_measured_zero(self):
        now=dt.datetime.now().astimezone().replace(microsecond=0)
        data=parse_usage({'range':'7d','generatedAt':now.timestamp()*1000,'entriesTruncated':True,'providers':[
            dict(provider='A',totalTokens=0,requests=2,reportedRequests=0),
            dict(provider='B',totalTokens=0,requests=1,measuredRequests=1),
            dict(provider='C',totalTokens=3,requests=1,reportedRequests=1,inputTokens=None)]},'7d')
        self.assertIsNone(item_usage(data,'absent',now))
        self.assertIsNone(item_usage(data,'A',now))
        self.assertIsNone(data['providers']['A']['totalTokens'])
        self.assertEqual(item_usage(data,'B',now)['totalTokens'],0)
        self.assertEqual(item_usage(data,'B',now)['reportedRequests'],1)
        row=item_usage(data,'C',now)
        self.assertEqual(row['totalTokens'],3)
        for key in ('inputTokens','outputTokens','cachedInputTokens'):
            self.assertIsNone(row[key])

    def test_legacy_totals_and_explicit_no_reports(self):
        now=dt.datetime.now().astimezone().replace(microsecond=0)
        cases=[
            (dict(totalTokens=42,requests=2),42,None),
            (dict(totalTokens=42),42,None),
            (dict(totalTokens=42,requests=2,reportedRequests=None,measuredRequests=1),42,1),
            (dict(totalTokens=42,requests=2,reportedRequests=0,measuredRequests=1),None,0),
            (dict(totalTokens=0,requests=2),None,None),
            (dict(totalTokens=0),None,None),
            (dict(totalTokens=0,requests=0),0,None)]
        for fields,total,reported in cases:
            with self.subTest(fields=fields):
                self.assertIs(known_total(fields),total is not None)
                report=dict(range='today',generatedAt=now.timestamp()*1000,providers=[dict(provider='A',**fields)])
                data=parse_usage(report)
                self.assertEqual(data['providers']['A']['reportedRequests'],reported)
                row=item_usage(data,'A',now)
                if total is None:self.assertIsNone(row)
                else:self.assertEqual(row['totalTokens'],total)
        data['providers']['A']=None
        self.assertFalse(known_total(None))
        self.assertIsNone(item_usage(data,'A',now))

    def test_duplicate_provider_totals_are_ambiguous(self):
        first=dict(provider='A',totalTokens=42)
        for second in (first,dict(provider=' A ',totalTokens=1)):
            with self.subTest(second=second),self.assertRaisesRegex(ValueError,'Duplicate provider'):
                parse_usage(dict(range='today',generatedAt=1700000000000,providers=[first,second]))

    def test_invalid_counters_do_not_become_zero(self):
        for key,value in [('totalTokens',v) for v in (None,False,-1,0.1,float('inf'),float('nan'))]+[
                ('requests',False),('reportedRequests',-1),('outputTokens',0.5)]:
            row={'provider':'A','totalTokens':1,key:value}
            with self.subTest(key=key,value=value):
                if key in ('totalTokens','requests','reportedRequests'):
                    self.assertFalse(known_total(row))
                with self.assertRaises(ValueError):
                    parse_usage({'range':'today','generatedAt':1700000000000,'providers':[row]})

    def test_fetch_uses_same_executable_and_optional_configured_list(self):
        usage=json.dumps({'range':'today','generatedAt':1700000000000,'providers':[]})
        for listing,expected in [({'configured':[{'name':' A '},{'name':'A'},{'name':' '},None]},['A']),
                                 ({'configured':[]},None),([],None)]:
            with self.subTest(listing=listing),patch('sidebar_data.find_usage_executable',return_value='local-ocx'), \
                    patch('sidebar_data.subprocess.run',side_effect=[Mock(stdout=usage),Mock(stdout=json.dumps(listing))]) as run:
                self.assertEqual(sidebar_data.fetch_usage().get('configuredProviders'),expected)
                self.assertEqual([call.args[0] for call in run.call_args_list],[
                    ['local-ocx','usage','--range','today','--surface','all','--json'],
                    ['local-ocx','provider','list','--json']])

    def test_horizontal_offset_defaults_and_bounds(self):
        config={'version':1,'items':[{'id':'weekly','type':'weekly_quota','label':'周额度','enabled':True}], 'services':[],'shortcuts':[]}
        from sidebar_data import validate_config
        self.assertEqual(validate_config(config)['horizontalOffset'],0)
        config['horizontalOffset']=40;self.assertEqual(validate_config(config)['horizontalOffset'],40)
        config['horizontalOffset']=41
        with self.assertRaises(ValueError):validate_config(config)


class UsageExecutableTests(unittest.TestCase):
    @patch('sidebar_data.sys.platform','darwin')
    def test_mac_path_precedes_local_bins(self):
        with patch('sidebar_data.shutil.which',side_effect=[None,'/path/opencodex']) as which:
            self.assertEqual(sidebar_data.find_usage_executable(),'/path/opencodex')
            self.assertEqual([call.args[0] for call in which.call_args_list],['ocx','opencodex'])

    @patch('sidebar_data.sys.platform','darwin')
    def test_mac_checks_executable_files_in_order_and_never_windows(self):
        dirs=[Path('/custom/bin'),Path('/home/user/.opencodex/bin'),Path('/opt/homebrew/bin'),Path('/usr/local/bin')]
        paths=[folder/name for folder in dirs for name in ('ocx','opencodex')]
        with patch.dict(os.environ,OPENCODEX_HOME='/custom'),patch.object(Path,'home',return_value=Path('/home/user')), \
             patch('sidebar_data.shutil.which',return_value=None),patch.object(Path,'is_file',return_value=True), \
             patch('sidebar_data.os.access') as access:
            for index,path in enumerate(paths):
                access.reset_mock()
                access.side_effect=lambda candidate,mode: candidate==path and mode==os.X_OK
                self.assertEqual(sidebar_data.find_usage_executable(),str(path))
                self.assertEqual([call.args[0] for call in access.call_args_list],paths[:index+1])
            access.reset_mock()
            access.side_effect=None
            access.return_value=False
            with self.assertRaises(FileNotFoundError):sidebar_data.find_usage_executable()
            self.assertEqual([call.args[0] for call in access.call_args_list],paths)

    @patch('sidebar_data.sys.platform','win32')
    def test_windows_install_fallback(self):
        with patch('sidebar_data.shutil.which',return_value=None),patch.object(Path,'is_file',return_value=True), \
             patch('sidebar_data.os.access',return_value=True):
            self.assertEqual(sidebar_data.find_usage_executable(),str(Path(r'C:\Program Files\OpenCodex\ocx.exe')))


if __name__=='__main__':unittest.main()
