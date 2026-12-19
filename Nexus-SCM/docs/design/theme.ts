import type { ThemeConfig } from "antd";
export const nexusTheme: ThemeConfig = {
 token: {
   colorPrimary:"#00776B",colorSuccess:"#147541",colorWarning:"#915000",colorError:"#B42336",
   colorInfo:"#245DA6",colorText:"#172639",colorTextSecondary:"#536479",
   colorBgLayout:"#F4F6F9",colorBgContainer:"#FFFFFF",colorBorder:"#C8D2DF",
   colorBorderSecondary:"#E3E8EE",fontSize:14,borderRadius:8,controlHeight:36,
   fontFamily:'Arial, "PingFang SC", "Microsoft YaHei", sans-serif'
 },
 components:{
   Layout:{siderBg:"#101E30",headerBg:"#FFFFFF",headerHeight:64},
   Menu:{darkItemBg:"#101E30",darkItemColor:"#B9C6D5",darkItemSelectedColor:"#65EFCF",darkItemSelectedBg:"#164440"},
   Table:{headerBg:"#F4F6F9",rowHoverBg:"#EEF8F7",cellPaddingBlock:12,cellPaddingInline:16},
   Card:{bodyPadding:20,borderRadiusLG:12},
   Button:{primaryShadow:"none"}
 }
};
