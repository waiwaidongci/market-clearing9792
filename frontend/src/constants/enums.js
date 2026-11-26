export const ROLE = {admin:'复核主管', analyst:'分析员', viewer:'只读查看'};
export const STATUS = {queued:'排队中', running:'正在计算', complete:'计算完成', failed:'运行失败'};
export const REVIEW = {pending:'待复核', accepted:'已通过', returned:'已退回'};
export const ARCHIVE = {
  pending:'待归档', archiving:'归档中', archived:'已归档待核对', verified:'已核对待清除',
  purged:'在线已清除', corrupt:'档案损坏',
};
